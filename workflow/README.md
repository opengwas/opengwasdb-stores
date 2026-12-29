# Workflows

Two workflows, deliberately separate, meeting at the accepted Release Bundle.

| | | |
|---|---|---|
| `Snakefile` | Phase A | accepted bundle -> validated Store Release |
| `generate.smk` | Phase B | frozen Source Inventory -> candidate bundle (coarse wiring; the operator entry point is `pixi run generate-candidate`) |

Store Release Build is `Snakefile`, `release.py` and the `ogstores` package
(`src/ogstores`). Manifest Generation is the `manifest_generation` package
(`src/manifest_generation`), which `generate.smk` only wires. Store Release Build imports nothing from Manifest Generation; both
may import the Release Bundle contract (`tests/packaging/test_boundary.py`).

They share no DAG. The reason is not that one graph would be complex: the
accepted bundle is a boundary *only because a human froze it*. Span both
phases with one DAG and Snakemake will correctly, silently, regenerate a
bundle and rebuild a 71 GB Store because a generator config changed upstream,
and the acceptance gate stops existing.

## Phase A Operator Interface

Phase A is driven by `workflow/Snakefile`:

```sh
pixi run release OGS-00003                                 # one registered release, plus any parent it needs
pixi run release OGS-00003 OGS-00004                       # several registered releases; lineage order is resolved
pixi run release OGS-00003 --config artifact_root=/path    # ids first, then config overrides
pixi run release OGS-00005 --config force=1                # replace a published release, archiving the old one
pixi run index                                             # regenerate master list, summaries, by-label/
```

A release target must be an ID currently registered under `stores/`; use
`stores.tsv` to find valid IDs. IDs shown in commands are real targets, not
placeholders. Post-steps follow the selected command's Store-format support:
`rho` is planned for Dense and Hybrid Stores (a Hybrid's Rho Matrix is built in its Dense Component) and refused for Ragged, `overview` is Dense/Hybrid-only because Ragged's
closed Store envelope excludes `overview.html`, and `clump` (`post.clumps: true`)
is planned for every layout, after `rho`, at format 0.3.0. It needs an explicit
`post.ld_stores` mapping (`ANCESTRY: /data/opengwasdb/ld-stores/<dir>/<name>.store`, the LD Store itself), which
is never defaulted; `validate` is given the same `--ld-store` pairs so that
`clumps.reclump` runs. A recipe that declares `post.clumps` with no mapping is
refused at planning.

`pixi run release` and `pixi run release-dry` run `workflow/release.py`, the
supported entry point (#195). Around one Snakemake run it:
- refuses a release whose Release Status does not allow a build (only
  `accepted`, `built` and `validated` are buildable; #247), before
  anything is written. `all` means every buildable release, and the entry
  point, `--dry-run` included, lists each one it leaves out and why;
- completes any publication a crash interrupted;
- refuses a published release unless it is named with `--config force=1`, and
  refuses a release holding a leftover records snapshot;
- snapshots what a forced run may replace;
- settles the run afterwards.

It accepts only release ids, `--config`, `--cores`, `--dry-run`, `--keep-going`,
`--rerun-incomplete` and `--resolve-snapshot restore|delete`. `--no-hooks`, `--touch` and other unsafe options are
refused before anything is written, and `--dry-run` writes nothing. An
up-to-date release is a no-op.

A forced run copies the release's `records/` to `records.before-force-<UTC>/`.
Publication is one transaction, recorded in `publication.json` until it is
complete. The old Store, those records and a copy of its `validation.yaml` move
to `replaced/<UTC>/`, and nothing deletes them; each archive holds a full Store.
The entry point removes that marker only once Snakemake has finished the
register job, so a crash after publication starts is always finished by the
next run. A crash before it leaves the old release in place, with a snapshot
that blocks the release until an operator runs `pixi run release <ID>
--resolve-snapshot restore` (or `delete`).

Two runs never touch one release at once. Each run holds an exclusive lock
per release (`<artifact-root>/.release-locks/<ID>.lock`) from recovery to
settlement, so a run of a release that is already running is refused with "a
run of `<ID>` is in progress (pid …)". Ctrl-C or SIGTERM stops Snakemake,
restores the records a forced run had begun to replace, and exits 130 or 143.

Running `snakemake --snakefile workflow/Snakefile` directly bypasses all of
this except the Snakefile's own `onstart` refusals, which `--no-hooks` disables.
They refuse an unbuildable bundle as the entry point does, and the
Snakefile's `all` target expands only to buildable bundles.
See the specification's Safety section.

### Checking the Artifact Root against the registry

```sh
pixi run check-artifact-root \
  --json docs/artifact-root-check.json --markdown docs/artifact-root-check.md
```

The Artifact Root check (#510) compares the committed Release Bundles with
the Artifact Root on this host, read-only. It reports a `built` or `validated`
bundle with no Store, a release directory with no bundle, a Store whose bundle
is `candidate`, `accepted`, `superseded` or `withdrawn`, a broken `by-label`
link, and a pending `publication.json` or staged `.partial` Store. It exits 1
for a missing Store or a broken link, and 0 otherwise. A status disagreement
does not fail it: a release completing its own Store is `accepted` while its
first Store is published. Run it, and commit the report:

- before and after any migration or re-registration that changes Artifact
  Root paths;
- at the finish of a Store epic.

What to do about a finding (rebuild, withdraw, finish a publication) is the
operator's decision; the check changes nothing. See the specification's *The
Artifact Root check*.

### A reference-completed release is published twice under one id

A Dense release whose bundle declares `completion_state: reference_completed`,
a `build` block and a `complete` block, with no `derived_from`, completes its
own Store (ADR 0037). One `pixi run release <ID>` does both phases, with no
`--config force=1`:

1. **Build phase:** the same steps and records as an observed-only release
   (`build`, the declared post steps, `validate`, `register`). Its `register`
   publishes the Observed-Only Store at `<ID>/store.opengwasdb`, so it is
   queryable while completion runs.
2. **Completion phase:** `complete` reads that published Store and writes
   `<ID>/store.opengwasdb.partial`, the completion's post steps and
   validation run there, `completion-observed-view-check` confirms the staged
   Store keeps every observed association of the published one (a failing
   check publishes nothing and leaves the published Store as it was; read
   `<ID>/work/observed-view-check.json`), and `completion-register` replaces the Observed-Only
   Store with the completed one through the same publication transaction. The
   completed Store keeps the id as its Store identity and has its own release
   identity, `<ID>-completed`.

The completion phase's records are `complete`, `completion-rho`, `completion-clump`,
`completion-indexed-subset-<name>`, `completion-overview`,
`completion-validate`, `completion-observed-view-check` and
`completion-register`. They never overwrite the
build phase's, and both sets stay in `records/`. The completion phase takes
no records snapshot. Once the completed Store is published it deletes the
Observed-Only Store, which the completed Store contains, so the id keeps one
copy on disk. Its archive, `replaced/<UTC>/` (suffixed `-2`, `-3`, … when that
name is taken), holds no Store: a copy of the replaced release's
`records/register.json` and of the passing
`records/completion-observed-view-check.json` under `records/`, and the
replaced `validation.yaml`. The bundle's `validation.yaml` then describes the
completed Store and names the archive. A crash during the deletion is finished
by the next run. A forced run archives the Store it replaces in both phases.

A failed or interrupted completion leaves the Observed-Only Store published
and the build phase's records untouched. The next `pixi run release <ID>`,
with no `--config force=1`, resumes it from the missing completion-phase step
(#305). An interrupted `complete` is resumed from its checkpoint,
`<ID>/.store.opengwasdb.partial.checkpoint`, with
`opengwasdb complete-dense-resume`, so hours of imputation are not repeated.
The workflow records the planned argv a completion starts from, and the
engine commit that starts it, in `<ID>/work/complete.started.json`, and
resumes only when that is the argv planned now, under that engine (#253). If
the bundle's `complete` block has changed since, the engine has moved, or the
checkpoint was not started by this workflow, the run refuses, naming why,
and keeps the checkpoint. A start record from before #410 names no engine; it
resumes only when the phase's step records all name the installed engine.
Every other step may run under a newer engine than the phase's earlier steps,
and `register` records each engine the phase used (#410). Only `--config force=1` discards a checkpoint; it
then rebuilds both phases.

The preflight lets an unforced run through only when every job it schedules
for a published release is a completion-phase job, and the release's records
show its Observed-Only Store published and not yet completed
(`records/register.json` without `records/completion-register.json`). A run
that would rebuild any part of the build phase is refused as before.

**A Store published as Observed-Only can be completed later.** Its accepted
`observed_only` bundle may gain a `complete` block and switch to
`completion_state: reference_completed`. That is the only change an accepted
bundle allows (ADR 0037). Then `pixi run release <ID>` runs the completion
phase alone. For a bundle that completes its own Store, the entry point
refuses, before any job runs and naming what changed, a bundle that no longer
plans the Store it published:
- a different argv for a step that wrote the Store (`variant-reference`,
  `build`), or such a step added or dropped;
- a different membership (the derived build manifest, and the Analyses it
  excludes);
- once the completion phase has published, a different `complete`.

A post step is a re-runnable in-place addition, so a new post-step
declaration passes this check, and so does a post step the planner now plans
differently. A new `top-hits`, `rho` or `clump` declaration is added to the
published Store in place (next section); any other new post step's job is
still a job over a published Store, so the #195 guard refuses it unless the
run is forced. Observed-only and two-id releases are not checked here. A direct
`snakemake` run refuses a changed bundle only when it schedules a job
(`onstart`): one with nothing to schedule writes nothing, and has none of the
entry point's recovery or settlement either. `release.yaml`'s prose and
provenance are left to review. `--config force=1` still rebuilds a named
release from its bundle as it now stands.

### Adding missing post steps to a published Store

A recipe that gains `post.rho`, `post.clumps` (with its `post.ld_stores`
mapping) or a standalone `post.top_hits` after its Store was published gains
them in place, with no rebuild and no `--config force=1` (#528, ADR 0044):

```sh
pixi run release-dry OGS-00015   # shows the plan; writes nothing
pixi run release OGS-00015       # adds them, validates, publishes, registers
```

For a completed Hybrid the plan begins with `recount-top-hits` (`completion-recount-top-hits` in a completion phase), which corrects the stale `n_hits_*` counts in place before the other additions (opengwasdb#509, ADR 0044's 26 Nov 2026 amendment). It runs only alongside additions, and a fresh or forced build never plans it.

The plan is the missing steps (`rho`, `clump`, or `completion-rho`,
`completion-clump` for a Store completed under its own id), the declared
`overview` regenerated after them (its record missing is enough on its own),
the phase's `validate` and its register. A Dense build and every completion
build the Top-Hit Index inline, so no `top-hits` step is added there; a Ragged
build phase's is. A later step such as an Indexed Variant Subset is not rerun.
A `clump` record from another LD Store mapping, or a missing or failed
`validate` record, is not current, and is planned again. The run:

- refuses, writing nothing, a bundle whose Store-writing steps or membership
  no longer match the published Store's records, a Store path that is a
  symlink, a published Store that is not format 0.3.0, a killed run's
  leftovers, a runtime that is not the locked engine, and a filesystem that
  cannot copy by reflink (named; there is no full copy);
- copies `records/` to a snapshot and stages the Store at
  `<ID>/store.opengwasdb.partial` with `cp -a --reflink=always`, so the copy
  shares the Store's blocks;
- runs the steps and `validate` (with its `--ld-store` pairs) there. A Store
  `pixi run publish-rewrite` published is refused for a warning that is not a
  deviation its conversion records (ADR 0043);
- publishes the copy through the usual transaction: the old Store, its records
  and its `validation.yaml` move to `replaced/<UTC>/`.

Any failure before publication (a failed step, a validation error, Ctrl-C,
SIGTERM) removes the copy and restores `records/`: the published Store and
`validation.yaml` are as they were, and the failed step's record is kept as
`<ID>/work/post-additions-refused-<UTC>-<step>.json`. An interruption exits 130
and says whether it was rolled back, the publication had begun, or it had
finished; a begun one is finished by the next `pixi run release <ID>`, which
also finishes clearing Snakemake's metadata for the release's records. The new `validation.yaml` is
the published one with what the run measured (`has_rho`, `has_clumps`,
`n_loci_5e8`, the verdict, size and format) and a `post_additions` entry; its
lineage, `acceptance` and a rewrite's `rewrite` block are kept.

Afterwards the release stays settled: a second `pixi run release <ID>`,
`pixi run release all` and a direct `snakemake` find nothing to do, though a
later step's record is now older than the added one before it. A newer build
manifest still schedules the build, and `--config force=1` still rebuilds the
whole release. A changed Store-writing step or membership, or a register
record that did not succeed, is refused by name, named or under `all`, never
reported as up to date. Name each release to add to it: `all` never adds. A
release that completes its own Store and has not yet published its completion
is completed first, with the post steps in its completion phase. A run on a
hosted Store replaces a published Store, so it needs the owner's approval of
command, host and budget.

### Variant References declare indel semantics

The `variant-reference` pre-stage invokes the engine extractor and preserves its
marker v1 through atomic staging. A present reference is skipped as `provided`;
registration records `provided` or `extracted` as acquisition provenance only.
Neither value proves allele orientation. Builds and Store Audit consume the
reference through the engine reader: an unmarked indel fails with a regeneration
instruction, while unmarked SNV-only lists remain usable (engine ADR 0079 §9).
The marker declares reference-first production semantics, not independent
biological verification. There is no stores orientation flag or allele swap.

Do not stamp old sorted ALIDs, including detached Store Variant Tables. Generate
a separate reference from reference-declaring sources. Production regeneration
or replacement under `/data/opengwasdb/reference` needs an owner choice of
resources, timing, backups and receipts; updating this code authorizes no data
operation. See the [gnomAD recipe](../resources/reference-resources/gnomad-v4-common-hg38/README.md).

### Completing a published release again

To move a published Dense or Hybrid release to another LD panel, or change another `complete` option, edit the recipe's `complete` block, declare the next `release_revision`, and merge that. Then, from an up-to-date checkout:

```bash
pixi run recomplete OGS-00014 --dry-run   # checks the release and shows the steps; writes nothing
pixi run recomplete OGS-00014             # runs them, or resumes an interrupted run
```

Nothing is read from the study files: the observed associations come from the live Store, which serves until the new release replaces it. The old release is kept under `replaced/<UTC>/`. A plain `pixi run release` would build from source instead. See the [workflow specification](../docs/spec/store-release-workflow.md), Safety.

### Temporary files

Steps write temporary files to `<artifact root>/<store id>/tmp`, and the Snakemake run itself to `<artifact root>/.tmp`, never `/tmp`: `/tmp` is on a small root filesystem and a large build's spill fills it (#312). The release sets `TMPDIR`, `TMP` and `TEMP`; there is nothing to configure. A step killed mid-run (a signal, or `ENOSPC`) leaves its spill there until it is removed by hand (#316).

### Production Execution vs. Fixture-Scale Tests

- **Workflow tests (`tests/workflow/`) are fixture-scale**: they exercise DAG wiring, command line composition, transaction staging (`.partial`), publication gating, and step resumption using temporary mock bundles and mock executables without requiring multi-gigabyte production data or reference panels.
- **Production builds require source and reference preflight**: before executing a real release pipeline, the operator must verify that all declared raw sources (e.g. GWAS-SSF, VCF, or BESD prefixes) and reference panels (e.g. LD panels, reference allele frequency tables) exist at their configured paths.
- **The all-seven command**:
  ```sh
  pixi run release OGS-00001 OGS-00002 OGS-00003 OGS-00004 OGS-00005 OGS-00006 OGS-00007
  ```
  **Must NOT be run until configured inputs exist.** Running this without the required source data and reference resources present will fail at preflight or step execution.

See `docs/spec/store-release-workflow.md`.

## Phase B Operator Interface

Manifest Generation's one pipeline (issues #153, #287) is driven by its entry
point, `python3 -m manifest_generation.generate_candidate`
(`src/manifest_generation/generate_candidate.py`), exposed as one Pixi task. It
runs any release config (`docs/spec/release-config.md`): freeze, preflight,
prepare, resolve, verify, render and emit.

```sh
pixi run generate-candidate OGS-00011 \
  --config resources/generators/gwas-catalog-eur-hybrid/release-eur-hybrid-full.yaml \
  --cores 64
```

See `docs/spec/store-release-workflow.md` for the stages (`--stage`), reuse,
emit and human-review details. `workflow/generate.smk` wires the same stages as
an optional coarse DAG for a future multi-release batch:

```sh
snakemake --snakefile workflow/generate.smk --cores 64 \
  --config store_id=OGS-00011 \
           config=resources/generators/gwas-catalog-eur-hybrid/release-eur-hybrid-full.yaml \
           snapshot_id=gwas-catalog-ssf-eur-hybrid-2026-10-24 \
           work_root=/data/opengwasdb/work/gwas-catalog-eur-hybrid \
           registry_root=stores
```

The per-Analysis pool and checkpoints stay inside the resolver
(`opengwasdb resolve-analyses`), so the DAG never loads a genome-scale reference
once per Analysis. Its records are kept in the Source Collection's Resolution
Area under the resolution root (`resolution_root=<dir>`, default
`OPENGWASDB_RESOLUTION_ROOT`, else `ogstores.yaml`) and shared by every
Selection (#284); every run reuses them, so there is no resume switch. The
`resolve` rule's output is the Work Root's resolution receipt. Store Release
Build never reads the Resolution Area.
