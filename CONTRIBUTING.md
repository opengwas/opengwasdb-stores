# Contributing to opengwasdb-stores

This repository is the registry and orchestration layer for OpenGWASDB Store
Releases. It records what should be built and the evidence that it was built
correctly; reusable source readers, Store builders, and query behavior belong in
the sibling `opengwasdb` repository.

`CONTEXT.md` is the authority on project vocabulary. Use its terms in code,
configuration, documentation, issue comments, and commit messages.

**Sign the Contributor License Agreement first.** opengwasdb-stores is released
under GPL-3.0-only ([LICENSE](./LICENSE)), and the University of Bristol holds
the copyright. Every contribution from outside the University needs a signed
Harmony agreement; [CLA.md](./CLA.md) says which one and how to sign it. The CLA
bot asks on your first pull request into `main`, and a pull request is not
merged until it passes.

## The principle everything else serves

**A wrong answer that looks like a right answer is the worst outcome this
project can produce.**

Store construction can fail silently: a source column can be interpreted as the
wrong allele, a file can be omitted, or a partial Store can look complete. Three
habits follow:

1. Fail loudly rather than silently skipping, coercing, or substituting data.
2. Keep absence distinct from zero and from a reference-derived value.
3. Add a validation rule whenever a new silent-failure class is discovered.

## Branches

```text
feature branch  ->  main
```

- `main` is the stable repository state **and the only branch**: a pull request
  lands there directly, one issue or coherent change at a time.
- Feature branches start from `main` and return to it. Do not mix unrelated
  clean-up into one. Preserve a contributor's existing working-tree changes and
  resolve overlapping edits explicitly.

## Every merge to `main` is a version

A merge to `main` is tagged `vX.Y.Z` by `.github/workflows/release.yml`, and the
package's version comes from that tag through `setuptools-scm`
(`[tool.setuptools_scm]` in `pyproject.toml`), so a release checkout reports its
own release number and a checkout past it reports a development version such as
`0.1.1.dev4+g1a2b3c4`. Nothing is committed back to `main`: the tag is the
version.

**A release run reconciles, it does not just react.** GitHub keeps one pending
run per concurrency group and discards the rest, so three quick merges cannot be
trusted to produce three runs. Each run therefore publishes every first-parent
commit after the newest `v*` tag that has no tag yet, and any tagged commit whose
GitHub Release is missing and is newer than the newest Release there is, oldest
first. Publication is two steps — push the tag, create the Release — and each is
decided by **the remote**, which `git ls-remote` is asked: a tag a failed push
left behind is pushed on the retry, and a tag naming another commit is refused
rather than moved, before anything is published about it. A run that dies
halfway is finished by the next push or by re-running the workflow. A burst is a
handful of merges; a run that finds more than 20 owed stops instead of publishing
them, because a whole merged branch is not a burst — at the cutover the merge
commit is tagged before it is pushed.

Each version's release notes are the **changelog fragments** that pull request
added, so a pull request that changes what this repository is adds one under
`changelog.d/`, and a pull request with no user-visible effect says so with the
`no-changelog` label. A **source** is a change under `src/`, `workflow/`,
`tools/`, `resources/` or `stores/`; `docs/` alone is not one, so a report, a
specification or an ADR needs no fragment. `changelog.d/README.md` says what a
fragment should contain.

`tools/release.py` reads the fragment types a pull request added and picks the
strongest bump. Below `1.0.0` the minor number carries breaking changes:

| fragment type | write it when | bump |
|---|---|---|
| `breaking` | a Release Bundle field, a task name or a CLI surface changes incompatibly | minor |
| `added` | a new capability, backwards compatible | minor |
| `changed` | an existing behaviour changes | minor |
| `fixed` | a defect is fixed, and nothing else changes | patch |
| `internal` | the change is real but invisible to an operator or a reader | patch |

With no previous tag the same rule applies from `0.0.0`, so the first feature
release is `0.1.0`. The check that a fragment was added is CI's `changelog` job,
and it runs the same script locally:

```sh
pixi run -e dev python3 tools/check_changelog.py --base-ref origin/main
```

Two read-only questions about a release, both answered without touching
anything. `plan` lists every merge `main` is owed a version for, and what each
still needs; `next` answers for one merge by hand:

```sh
pixi run -e dev python3 tools/release.py plan --repository opengwas/opengwasdb-stores
pixi run -e dev python3 tools/release.py next --previous-tag v0.1.0 \
    --fragment changelog.d/<slug>.<type>.md
```

A development version in an editable install is frozen at the commit it was
installed from, so `pixi install` (or `pixi reinstall --locked -e dev`) is what
refreshes it — CI checks the installed version against the tags for exactly
this reason.

## Worktrees

A worktree is a second working directory backed by the **same** `.git`
database, so several branches can be checked out at once without stashing.
Agents use them heavily — one per task — and they accumulate silently: this
repository reached 54 before anyone counted.

Two facts make them safe to be relaxed about:

- **Removing a worktree does not delete its branch or its commits.** Those live
  in the shared `.git`. A worktree is a *view*, and removing one throws away
  only the view.
- **The same branch cannot be checked out in two worktrees.** Git refuses. This
  is the rule that actually bites.

### The rule

> **The branch a human is reading must never be checked out in an agent's
> worktree.**

A feature branch lives in the primary checkout, where it can be opened in an
editor and watched while work continues. If an agent checks it out in a
worktree, the human cannot have it — which is the failure this rule exists to
prevent.

So:

```text
primary checkout          feat/<name>            read by a human, never by an agent
  worktree per task       ticket/<n>-<slug>      one agent, one ticket
                              |
                              +--> merged into feat/<name> by an orchestrator
```

Each ticket gets its own worktree and its own branch. An orchestrator merges
each one into the feature branch when it is green. Where tickets declare
blocking edges, those edges are the merge order.

### Naming

```text
feat/<name>          a feature branch, in the primary checkout
ticket/<n>-<slug>    one ticket's work, in its own worktree
```

### Where they live

Worktrees live under `/data/opengwasdb/work/worktrees/<name>`, not `/home` or
`/tmp`: everything this project writes goes under `/data/opengwasdb`. Set
`TMPDIR` and `PIXI_CACHE_DIR` on `/data` too:

```sh
export TMPDIR=/data/opengwasdb/work/tmp PIXI_CACHE_DIR=/data/opengwasdb/work/pixi-cache
git worktree add /data/opengwasdb/work/worktrees/<name> -b ticket/<n>-<slug> origin/main
```

With the cache on the same filesystem as the worktrees, pixi reflinks or
hardlinks each environment from it, so a worktree's environment costs little
and `pixi install` is quick.

### Cleaning up

After a branch merges, remove its worktree. In bulk, let the command do it:

```sh
pixi run -e dev worktree-prune             # dry run: one line per worktree, and why
pixi run -e dev worktree-prune --sizes     # ... with each .pixi size
pixi run -e dev worktree-prune --apply     # remove the removable ones
```

It fetches `origin` first (`--no-fetch` skips that) and removes a worktree only
if it is not the primary checkout or the one you run it from, is not locked,
still has its directory, holds no other worktree inside it (that one would go
too), has HEAD merged into `origin/dev` or `origin/main`,
has no tracked changes and no untracked files, and has no running process using
it: a cwd, an **executable**, an open file, or a path under it in any word of a
command line (`bash -c '... > /x/wt/log'` counts; a relative path does not, and
a symlinked spelling inside a longer word, `--opt=/lnk/wt/x`, is not resolved).
Everything else is kept, with the reason and the matched path. Each worktree is
checked again just before it is removed, with plain `git worktree remove`; if
git refuses, it is kept and the error reported. It never deletes a branch, never
runs `git worktree prune` (a worktree whose directory is missing is kept, so its
commits are never orphaned), and exits non-zero only on errors, not because
something was kept.

What "merged" means. A worktree on a branch counts as merged if its HEAD is an
ancestor of `origin/dev` or `origin/main`, or `git cherry` finds every commit's
patch already there, which recognises a single-commit squash merge. A
multi-commit squash shows as not merged, which errs toward keeping it. An
empty commit is never evidence of a merge: `git cherry` calls it merged
whenever the target has some other empty commit, so it counts as unmerged. A
detached HEAD must be an ancestor, because `git cherry` ignores whitespace and
merge commits and removing the worktree would drop the only ref to its commits.

Limits to know:

- The process scan reads `/proc`. A process whose cwd and executable it cannot
  read (`root`, `sudo`, other users', or a privilege-separated one such as an
  `sshd` session) is checked by its command line only, so a worktree that only
  such a process has as its cwd, executable or open file is not noticed. A process of
  yours whose command line it cannot read keeps every worktree.
- An **ignored** file that cannot be regenerated (a scratch note in a
  `.gitignore`d directory, a local `.env`) is not detected: it goes with the
  worktree. Move such files out first.
- A worktree that is queued but idle, or a build checkout whose path a release
  receipt or record names, looks "merged, clean, unused". Lock it, with `git
  worktree add --lock` or `git worktree lock <path>`, and the command keeps it.
- `--sizes` counts each file's blocks, so on a reflinking filesystem it
  overstates what removal frees: shared blocks stay while another environment
  or the cache holds them.

The commands it runs are these, by hand:

```sh
git worktree list                 # every view, and what it has checked out
git worktree remove <path>        # remove one; its branch survives
git worktree prune                # forget views whose directory is gone
```

Before removing in bulk, check for work that exists nowhere else — uncommitted
files, and commits not reachable from any `origin` ref:

```sh
git -C <path> status --porcelain
git -C <path> rev-list --count HEAD --not --remotes=origin
```

Commit or tag anything that turns up. A branch merged into a pushed branch is
already safe, and a branch that reached a GitHub pull request is safe forever —
GitHub keeps `refs/pull/<n>/head` after the branch is deleted.

### Each worktree runs its own environment

The repository's Python code (`ogstores`, `manifest_generation`, `curation`)
installs editable into the pixi environments (`pyproject.toml`, #257), and an
editable install points at the checkout that ran `pixi install`. So run
`pixi install` in a new worktree and use its own environment there: borrowing
another checkout's (`pixi run --manifest-path <other>/pixi.toml -e dev python3
...` from this worktree) imports that checkout's code. The test runner refuses
to run this checkout's tests under an environment installed from elsewhere, or
with nothing installed.

Two tests are a deliberate exception. Both are in the workflow suite, and
both build a Store with the workflow as it was at an earlier revision. Each
runs that revision from a `git archive`, with the archive's own `src/` ahead of
the editable install on `PYTHONPATH`, so the old code, not this checkout's,
really runs. They exist because a Store built by older code must still be
completable, and must not be rebuilt or refused, without one:

- `TestWorkflowCompletingAStoreBuiltBefore304` (#305), at the revision before
  a release could complete its own Store;
- `TestWorkflowKeepingAStorePublishedBefore341` (#341), at the revision before
  `plan()` passed the declared Association Coverage to the Ragged builders, so
  that a Store published before that argument must still stay up to date and
  accept the completion the amendment check allows.

Installing an old revision instead would cost minutes on every CI run, for no
extra fidelity. The exception covers those two archived revisions only: this
checkout's own code and tests always import from the installed package.

## Repository boundaries

The repository tracks small, reviewable definitions and evidence:

- Source Collection and Reference Resource metadata;
- accepted Release Manifest bundles (`release.yaml`, `analyses.tsv`,
  `build.yaml`, and `validation.yaml`);
- Store-specific input-generation helpers and shared orchestration;
- small validation and build reports.

Raw summary statistics, built Stores, transient work directories, and large logs
live outside Git and are referenced by explicit paths or URIs. Shared source
reading, normalization, Store construction, and validation behavior belongs in
`opengwasdb` (ADRs 0012 and 0017).

Store-specific helpers may acquire and select data, but the shared Store Release
workflow begins at the fixed-input boundary documented in
[`docs/spec/store-release-workflow.md`](docs/spec/store-release-workflow.md).

## Repository layout

```text
stores/            Release Bundles, one per Store id
src/               all importable Python
  ogstores/          Store Release Build, and the Release Bundle contract both use
  manifest_generation/  Manifest Generation: sources -> candidate Release Bundle
    providers/         per-Source-Provider connector code
  curation/          Canonical Trait Mapping Table curation
  analysis_catalog/  Analysis Catalog: reads Release Bundles, publishes the catalog
workflow/          Snakemake wiring for both workflows, and the release entry point
resources/         inputs only
  reference-resources/ auxiliary build-time inputs
  annotations/         curated metadata that outlives a release
  inventories/         frozen Source Inventories
  generators/          release configs, reviewed tables and receipts
tools/             repository tooling that is neither a package nor an input
                   (including the release and the changelog check)
tests/             the suites, and the runner behind `pixi run test`
docs/              adr/ decisions, spec/ specifications, reports/ report sources,
                   rendered site
changelog.d/       one fragment per change; the next version's release notes
.github/           CI (workflows/ci.yml) and the release (workflows/release.yml)
```

Each kind of thing has one home (ADR 0038). `stores/` holds what this
repository produces. `src/` holds every importable module, `workflow/` wires
them into the two workflows, and `resources/` holds their inputs and nothing
else. Code that is neither a workflow's nor a test goes in `tools/`.
`tests/packaging/test_layout.py` enforces the layout:
- no Python outside `src/`, `tests/`, `tools/` and `workflow/`;
- no package outside `src/` and `tests/`;
- no code at all under `resources/`.

To place a new file:
1. Something the repository produces goes in `stores/`, or in `docs/` if it
   is a report.
2. Something a workflow reads as data goes in `resources/`.
3. Code a workflow imports or runs goes in `src/`, as a module run with
   `python3 -m`. A provider's acquisition script, in any language, goes in
   its `providers/<provider>/`.
4. A test goes in `tests/`, a report source in `docs/reports/`, and
   everything else in `tools/`.

A move never breaks a path that generation still reads: frozen inventory
provenance, the originals named there, and config inputs.
- Re-freeze under a new snapshot id, or leave the file where it is.
- An input whose content is unchanged may move with its recorded path, and
  the provenance pin that covers it, updated in place under the same snapshot
  id (ADR 0038).
- Any change to an input's content needs a new snapshot id.
- Paths recorded in `stores/` and in `generation-*.yaml` receipts are history
  and are never edited, and neither are the commands in a locked or
  preregistered record.

### `stores/`

One directory per Store id, named by its opaque `OGS-` identifier
(ADR 0022): `release.yaml`, `build.yaml`, `analyses.tsv`, `validation.yaml`.
Simultaneously the output of Manifest Generation and the fixed input of Store
Release Build. Also holds candidate releases (`status: candidate`), so what is
under consideration and what has been built appear in one list.

A bundle is immutable once accepted. A material change to membership or to the
Build Recipe is a **new** Store Release (ADR 0004), not an edit. The exception
is an accepted Increment Bundle (`increments/<nnnn>/`): a Reference-Completed
Hybrid's membership changes under the same Store id, as a new Store Release,
when the increment route splices it and folds it in (ADR 0045). Correcting
Analytical Metadata after publication is a Release Erratum. The one exception,
OGS-00011's re-emit under its own id before the first release (#478), is
recorded in ADR 0004, as are the regeneration of its staged 0.4.0 bundle that
the owner's #557 plan orders and the in-place amendment, ruled by the owner, that
lets its bundle describe its corrected release (#619).

This is the *only* home for a Release Bundle. The family-first archive that
once sat beside it held bundles in the pre-ADR-0022 schema and is gone (#252):
each of its bundles was either registered here under its own `OGS-` id or
retired, and git history keeps the retired ones. Nothing writes a bundle
anywhere else.

### `src/ogstores/`

Store Release Build: `bundle.py` (load and check a bundle), `plan.py` (Bundle
to argv -- the seam), `paths.py`, `run.py`, `index.py`, and the release entry
point's modules. It is a package of its own rather than part of `workflow/`
because Manifest Generation depends on the Release Bundle contract too: a
generator validates what it emits with `bundle.check()`. It also holds two
read-only command-line views of the registry, run with `python3 -m`:
`release_readiness` (the Store Release readiness view) and
`audit_indexed_subsets` (`pixi run audit-indexed-subsets`). `engine` says which
opengwasdb an executable is and which commit `pixi.lock` resolves, and
`engine_update` moves the lock (`pixi run engine-update`, #253).

Store Release Build imports nothing from Manifest Generation. Manifest
Generation imports from `ogstores` the Release Bundle contract (`bundle`) and
the registry layout it shares with Store Release Build: Store id and Artifact
Root paths (`paths`) and the master-list index (`index`). It also imports the
engine identity both workflows check against `pixi.lock` (`engine`; ADR 0035's
amendment, #253), and the contract's Increment Bundle half (`increment`;
ADR 0045, #546), which `bundle.check` applies, the emit writes an increment
against, and the increment route folds one by. `increment` is also the one
module besides `bundle` that reads `sidecars/quality_checks.tsv`: it checks an
increment's table as `bundle` checks a bundle's, and folds it by appending rows
and setting a drop's exclusion columns, never by reading a result to decide
membership. Manifest Generation and Increment publication share the
stdlib-only `directory_exchange` helper for atomic directory swaps.
`tests/packaging/test_boundary.py` enforces both directions.

### `src/manifest_generation/`

Manifest Generation (ADRs 0035 and 0036), installed editable like
`ogstores`. Its root holds the shared pipeline: the candidate workflow
(`candidate_workflow.py`), its entry point (`generate_candidate.py`, run as
`pixi run generate-candidate` or `python3 -m manifest_generation.generate_candidate`),
the release config it runs (`release_config.py`), the shared freeze over a
Source Collection's connector files (`freeze.py`), Source Inventory preflight
(`source_inventory.py`, `inventory.py`),
the Resolution Area where Resolution Records are kept once per Source
Collection (`resolution_area.py`), the one emitter (`emit.py`), Manifest
Generation's rules (`generation_rules.py`) and the helpers they share.
`check_bundles.py` (`pixi run bundle-check`) holds every committed bundle to the
contract and to those rules; it lives here because Store Release Build may not
import them.

A candidate run's working files are in two places outside Git. The Work Root,
`<output.work_root>/<store-id>/`, is one Store Release's: its preflight report,
resolver manifest, log, resolver index and resolution receipt. The Resolution
Area, `<resolution-root>/<source_collection_id>/`, is the Source Collection's:
every Selection resolves into it and reuses its records, and each receipt names
the records its bundle was decided from. The resolution root is deployment
configuration, resolved in the Artifact Root's order: the run's
`--resolution-root`, then `OPENGWASDB_RESOLUTION_ROOT`, then `ogstores.yaml`'s
`resolution_root`, then the built-in default. Store Release Build reads neither
(`tests/packaging/test_boundary.py`).

`providers/<provider>/` holds one Source Provider's connector code, each an
importable subpackage: acquisition and download scripts, metadata adapters,
and generators specific to that provider. Its non-Python scripts sit beside
the Python: GWAS Catalog's studies table (`ebi-studies.r`) and
re-materialisation (`materialise-gwas-ssf-ragged.R`), and OpenGWAS's GWAS-VCF
download. A provider that is inconsistent across its collections gets one
subpackage per Source Collection (ADR 0036): dbGaP is a host rather than one
collection, so the MVP (phs002453) acquisition and generator are
`providers/dbgap/mvp/`.

Everything here is imported as a module, never loaded by file path or through
`sys.path` (`tests/packaging/test_imports.py`). Run a module with
`python3 -m manifest_generation.<module>`.

### `src/curation/`

Canonical Trait Mapping Table curation (#161, #164): candidate retrieval, the
chooser, resumable curation rounds and promotion into
`resources/reference-resources/canonical-trait-mapping-efo/`. It runs in its
own pixi environment, outside the `main` solve group, so its dependencies
cannot change what a Manifest Generator or a build resolves
(`pixi run -e curation <task>`). `map-traits` runs a whole round for one new
release after its freeze; `generate-candidate` refuses phenotype labels it has
not assessed (ADR 0021).

### `workflow/`

Snakemake wiring. `Snakefile` is Store Release Build's DAG: it scans `stores/`
and wires dependencies, nothing else, and `release.py` is its entry point
(`pixi run release`). Per ADR 0023 it contains no source column name, no
manifest translation, and no layout branch -- each rule asks `ogstores.plan`
for a Step and hands it to `ogstores.run`.

`generate.smk` (Manifest Generation) lives here too, as coarse wiring over
`python3 -m manifest_generation.generate_candidate`. The two share no DAG: the accepted
bundle is a boundary only because a human froze it, and one graph spanning both
would silently regenerate a bundle and rebuild a Store when a generator config
changed. `workflow/` is also Snakemake's own namespace (`Snakefile`, `rules/`,
`scripts/`, `envs/`), which is why no package lives here.

### `resources/reference-resources/`

Auxiliary build-time inputs that are **not** the Source Collection of any
Store Release (ADR 0011): LD reference panels, reference allele-frequency panels,
ancestry-mixture references, QC panels, the Canonical Trait Mapping Table, and
the SomaScan target tables. Each carries a `resource.yaml` declaring kind,
ancestry, genome build, variant ID convention, and location. The scripts that
build or verify one are tooling, in `tools/reference-resources/<resource_id>/`
or, for the LD panels, `tools/ld-panel/`.

Small tables may be tracked here. Large panels live under the artifact root and
are referenced by path -- this repository is not an artifact store (ADR 0015).

### `resources/annotations/`

Curated metadata that may change *after* a Store Release is published without
changing the analytical asset -- Trait Annotations principally.

The distinction is deliberate and load-bearing. Re-curating a Trait Annotation
does not create a new Store Release; correcting Analytical Metadata, which
changes how the statistics are interpreted, does.

### `resources/inventories/`

Frozen Source Inventories with their provenance and, since #283, the selected
rows of the connector files they were frozen from. Generation reads them, never
a live source, so a change is a reviewed re-freeze under a new snapshot id,
never an edit.

### `resources/generators/`

Manifest Generation's inputs. `<generator>/` holds a generator's release
configs, reviewed tables, `generation-*.yaml` receipts and README; recorded
config paths and receipts resolve here, so they do not move. The code that
reads them is in `src/manifest_generation/`.

Every source's connectors and release config are on the shared pipeline
(ADR 0036), and `resources/` is inputs only: the last two R metadata resolvers
under `lib/metadata_resolvers/` were the only code left here, and #350 deleted
them once curation's round-trip proof moved onto the pipeline's Trait Ontology
Mapping. That is the code's migration, not a collection's: a collection's move
onto the pipeline is not finished until its full comparison run against the
accepted bundle is made and every difference explained. Both are made and
recorded in their generator READMEs: FinnGen's (`OGS-00017`) under
"Criterion 1: the full comparison" in
`resources/generators/finngen-r13/README.md` (evidence in
`/data/opengwasdb/work/288/`), and ukb-b's (`OGS-00009`) under
"Criterion 1: the full comparison against OGS-00009" in
`resources/generators/ukb-b/README.md` (evidence in
`/data/opengwasdb/work/289/`).

A generator's only output is a bundle directory. It never builds a Store, and
it invokes statistics rather than implementing them: if two Store Families
computing something differently would be a bug, it belongs in `opengwasdb`.

### `tools/`

Repository tooling that belongs to neither workflow and is not an input: the
LD-panel toolchain (`ld-panel/`), the release benchmarks and the proofs that
write `docs/benchmark-output/` (`benchmarks/`), the Reference Resources' build
and verify scripts (`reference-resources/<resource_id>/`), the environment
check (`env_check.py`, `pixi run env-check`), the report build (`build-site.sh`,
`pixi run docs`), the move of a published release to another Artifact Root
with its step records (`relocate_store.py`), and one-off analyses and spikes.
None of it is a package: each is run as a script, and the few tests that load
one by path are listed in `tests/packaging/test_imports.py`. If one starts
being run as a step in producing a Store Release, it belongs in
`src/manifest_generation/` or `workflow/`.

### `tests/`

One directory per suite, and `run_all_tests.py`, the runner behind
`pixi run test` (see Checks).

### `docs/`

Decisions (`adr/`), specifications (`spec/`), reports, and the pages the
project site renders from them. The site itself is og-dev-hub's
([`docs/site.md`](https://github.com/opengwas/og-dev-hub/blob/main/docs/site.md)):
it stages this `docs/` at the root of <https://blog.opengwas.io/og-dev-hub/>.
The sources of its rendered reports (`*.qmd`, `make-dashboard.r`) are in
`reports/`; `pixi run docs` renders each and copies it to the name the site
publishes, so a published link does not change when its source moves.

### `.github/`

CI, in `workflows/ci.yml`, and the release, in `workflows/release.yml`.
`ci.yml` installs from the committed `pixi.lock` and runs `env-check`, the
suites, `bundle-check`, the index regeneration (which must leave the tree
clean) and the docs smoke test. Each suite that builds Stores through the whole
release stack runs on a runner of its own (see Checks). Every job that builds
or installs the package checks out with full history and tags, because the
package's version comes from the tag. Its `changelog` job runs
`tools/check_changelog.py` on each pull request. `release.yml` tags the merge
to `main` and publishes its notes; it never commits.

## Metadata and scripts

- YAML holds nested configuration and metadata; TSV holds repeated tabular rows
  (ADR 0013).
- Keep Release Bundles self-contained. A Store Release's artifact path is a
  pure function of its identifier, `<artifact-root>/<store-id>/` (ADRs 0014 and
  0022; 0018's family-first layout is superseded).
- The artifact root is deployment configuration, not a bundle field. Resolve it
  with `paths.artifact_root()`: a workflow config override, then
  `OPENGWASDB_ARTIFACT_ROOT`, then the tracked `ogstores.yaml`, then the
  built-in default. Never commit an artifact root into a Release Bundle, so one
  immutable bundle can be built on CI, a laptop, or the production host.
- A committed `analyses.tsv` is an exact release selection. Do not silently add
  every file found in a directory at build time.
- Record source file names and checksums. Fail if a selected file is missing or
  its identity no longer matches. For the legacy monolithic BESD Store Releases
  (`OGS-00001` and `OGS-00002`), source identity is currently recorded only as an
  unverified path prefix on a single deployment host (`source_snapshot.besd_prefix`
  in `OGS-00001`; `OGS-00002` carries only `source_snapshot_id` and inherits lineage
  via `derived_from`), with no checksum, file list, or size recorded or checked.
  This is a known integrity gap tracked by open issue #134, not an equivalent
  alternative to checksums.
- Do not copy OpenGWASDB builder logic into this repository. Invoke a documented
  OpenGWASDB CLI subcommand with explicit arguments; `build.options` keys are
  flag names passed through verbatim, apart from the bounded planner exceptions
  recorded in ADRs 0023 and 0031.
- Comments should explain why a choice exists and cite the issue or ADR that
  constrained it.

## Decisions and documentation

Anything that constrains future work gets a numbered ADR in `docs/adr/`.
Supersede an earlier ADR explicitly rather than quietly contradicting it. A
workflow or file contract also needs a specification under `docs/spec/` in the
same commit as the implementation that adopts it.

Documentation is part of a change:

- update `CONTEXT.md` when the domain language changes;
- update `docs/release-metadata-schema.md` when bundle fields change;
- update the Store Release workflow specification when its boundary or DAG
  changes;
- regenerate reports rather than hand-editing measured values;
- update the sibling `opengwasdb` repository or open an issue there when a
  change requires a new reader, builder, manifest field, or validation behavior.

## Checks

Use the Pixi environments pinned by this repository:

```bash
pixi run env-check
pixi run bundle-check
pixi run catalog                 # the Analysis Catalog and its summary.html; see docs/spec/analysis-catalog.md
pixi run test
pixi run test-python
pixi run test-r
pixi run test --suite workflow   # one named suite (repeatable)
pixi run --environment docs docs-smoke
pixi run --environment dev catalog-summary-smoke   # smoke render of the catalog summary
```

`pixi run test` finds the Python suites itself (#257): every
`tests/**/test_*.py` and `tests/**/run_tests.py` is one. It is named after its
directory when that holds no other Python suite, when it is a `run_tests.py`,
or when the file is named after the directory; otherwise
`<directory>/<file>`, without `test_` and with `-` for `_`, which is also the
fallback when an R suite already has the directory's name. Adding one needs no
list edit; an R suite is listed in `tests/run_all_tests.py`.
Repository code imports from the installed package: nothing inserts the
repository root or `src/` into `sys.path` or hands them to a subprocess
through `PYTHONPATH`. `tests/packaging` enforces both rules.

Every suite runs side by side with the rest, with single-threaded BLAS and a
Snakemake working directory of its own (`OGSTORES_TEST_SNAKEMAKE_DIRECTORY`),
so no test touches the checkout's `.snakemake/`. The slowest suites
(`SHARDED_SUITES` in the runner) are spread over up to one process per job
(`--jobs`), each repeating the fixtures of the tests it runs. `pixi run test
--list-release-stack` names the suites that build Stores through the whole
release stack. CI gives each of them a runner of its own and runs everything
else with `--skip-release-stack`.

`bundle.check(bundle, registry_root=...)` is the executable Release Bundle
contract. It returns a list of every registry-side error it can find (an empty
list means valid) and never raises for invalid bundle content. The returned
list also carries a second channel, `.tolerated`, naming the suppressions the
#134 legacy exemption and a bundle Store Release Build will not build
deliberately tolerate -- with
their count and citation -- so a caller can surface the gap rather than read a
clean `[]` that silently erased it (issue #142). It reads only
files inside Release Bundles, plus a parent bundle when resolving
`derived_from`; it never opens a Store or inspects a Release Artifact. The
`bundle-check` task discovers every bundle under `stores/` and fails if any
error is returned, from the contract or from Manifest Generation's own rules
(`src/manifest_generation/generation_rules.py`, #250), and CI runs that task
explicitly. In particular, it rejects
a Build Recipe `artifacts` block because issue #126 moved the artifact root to
deployment configuration.

Run the checks relevant to a change. A behavior change to a script needs a test
that reproduces the failure it prevents. Assert that fixtures exercise the
intended source format, ancestry path, or Store layout before relying on their
result.

For a Release Bundle or generated report, also run the repository's applicable
schema and validation commands and inspect the resulting evidence. A successful
process exit is not proof that a scientifically valid Store was produced.

### Moving the `opengwasdb` engine

`pixi.toml` follows opengwasdb's `main`, where every merge is a tagged release.
`pixi.lock` holds the exact commit, and nothing else restates it (#253): the
release guard, Manifest Generation and every record read it from the lock or
from the engine that ran.

- At the start of a working session, run `pixi run engine-update`. It relocks
  to `main`'s tip, installs it, and checks that every store-build environment
  runs the locked commit and that it writes the Store format the guard accepts.
  A refused update puts the previous lock back.
- Commit `pixi.lock` on its own, with the version and commit in the message,
  never inside a feature change.
- A new `format_version` is not an update: change `REQUIRED_FORMAT_VERSION`,
  `docs/runtime.md` and the completion-parent rules deliberately, in their own
  change.

## Commits and pull requests

A commit message explains why the change exists, records relevant measurements
or validation, and references its issue. If a change alters a documented
contract, update the specification or ADR in the same commit.

A pull request that changes a source carries its `changelog.d/` fragment, or the
`no-changelog` label and a reason it is not needed (see "Every merge to `main`
is a version").

When reporting work, state what was completed, what was deliberately excluded,
which checks ran, and any external data that was unavailable. Do not describe a
partial build or unvalidated report as complete.

### Licence

By contributing, you agree that your contribution is licensed as described in
the CLA you signed. opengwasdb-stores is released under GPL-3.0-only
([LICENSE](./LICENSE)).
