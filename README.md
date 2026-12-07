# opengwasdb-stores

Registry and orchestration metadata for building many OpenGWASDB store releases.

This repository records what stores should exist, what source inputs define them,
how releases were produced, and what should be built next. It does not implement
OpenGWASDB source readers, normalisation, storage layouts, or query engines.

See [`CONTRIBUTING.md`](CONTRIBUTING.md) for the development workflow and
[`docs/spec/store-release-workflow.md`](docs/spec/store-release-workflow.md) for
the proposed fixed-input Store Release pipeline.

Every merge to `main` is a version: CI tags it `vX.Y.Z`, and its release notes
are the `changelog.d/` fragments that merge added (see CONTRIBUTING "Every merge
to `main` is a version"). The package's version comes from that tag, so
`importlib.metadata.version("ogstores")` names the release a checkout is at.

## Software Environment

All Python, R, Quarto, and native tooling (PLINK2, bcftools) is managed by
[Pixi](https://pixi.sh) from the root `pixi.toml`/`pixi.lock` (issue #41). A
fresh checkout needs only Pixi installed, plus access to any declared external
data. The sole execution interface is `pixi run <task>`:

```sh
pixi run env-check      # report/validate resolved tool + package versions
pixi run test           # every lightweight test suite (Python + R)
pixi run test-python    # Python suites only
pixi run test-r         # R suites only
pixi run materialise-gwas-ssf-ragged OGS-00006 \
  --qc-panel=resources/reference-resources/qc-panel-hg38/qc_panel.tsv
pixi run --environment docs docs   # render the reports the site serves
pixi run --environment ld-panel ld-acquire -- --help
pixi run --environment ld-panel ld-materialize -- --help
```

For a one-off script not wired to a named task, run it inside the environment
with `pixi run python <script>.py` or `pixi run Rscript <script>.R` rather
than invoking a bare interpreter or a sibling checkout's virtualenv.

## Model

```text
Source Collection
  -> Manifest Generation           (src/manifest_generation/)
  -> accepted Release Bundle       stores/OGS-00042/
  -> Store Release Build           (src/ogstores/, workflow/)
```

Two workflows, meeting at the accepted Release Bundle and sharing no DAG.
Store Release Build is specified in
[`docs/spec/store-release-workflow.md`](docs/spec/store-release-workflow.md).
Manifest Generation is the `manifest_generation` package under
`src/manifest_generation/` (#249): the shared candidate workflow and emitter at
its root, and each Source Provider's connector code (acquisition, metadata
adapters, provider-specific generators) under `providers/`. A source plugs in
through files: its release config and reviewed inputs stay under
`resources/generators/<generator>/`, and each release records the commands it
ran in `release.yaml:generator.commands`. What is still open is a Manifest
Generation Snakemake DAG (`workflow/generate.smk`), whose four boundary rules
are fixed so Store Release Build is not built against a moving target.

The single rule everything else follows from (ADR 0023):

> The only thing this repository computes on the path from an accepted Release
> Bundle to a built Store Release is an `opengwasdb` command line.

It does not read, rewrite, project, or validate a row of association or
Analysis data, and it does not inspect a built Store's internals. Where an
`opengwasdb` command cannot consume the canonical bundle, the fix is to
improve that command's interface upstream rather than to add a projection
layer here.

## Repository Layout

```text
stores/<store-id>/       Release Bundles plus generated summary.yaml
stores.tsv  STORES.md    generated master list and human view
src/                     all importable Python
  ogstores/                Store Release Build and the Release Bundle contract;
                           the readiness and indexed-subset audit CLIs
  manifest_generation/     Manifest Generation: the shared pipeline, the emitter,
                           the bundle-check CLI
    providers/               per-Source-Provider connectors (gwas_catalog, ukb_b,
                             dbgap, finngen, eqtlgen, opengwas), in any language
  curation/                Canonical Trait Mapping Table curation
workflow/                Snakemake wiring: Snakefile and release.py (Store Release
                         Build), generate.smk (Manifest Generation)
resources/               inputs only
  reference-resources/     LD panels, reference AF, trait mappings, QC panels
  annotations/             curated metadata that evolves after release
  inventories/             frozen Source Inventories
  generators/              release configs, reviewed tables, generation receipts
tools/                   repository tooling: ld-panel/, benchmarks/,
                         reference-resources/, the env check, the report build,
                         the release and the changelog check, spikes
tests/                   the suites, and run_all_tests.py behind `pixi run test`
docs/                    adr/ decisions, spec/ specifications, reports/ report
                         sources, and the pages og-dev-hub's project site
                         renders (https://blog.opengwas.io/og-dev-hub/)
changelog.d/             one fragment per change: the next version's notes
.github/workflows/       CI: the suites, bundle-check, the index, the docs smoke
                         test and the changelog check; the release of every merge
CONTEXT.md               project language
```

Each kind of thing has one home (ADR 0038). `stores/` is what this repository
produces. `src/` holds all its importable code: Store Release Build
(`src/ogstores`) and Manifest Generation (`src/manifest_generation`) meet only
at the Release Bundle. `workflow/` wires them, `resources/` holds only their
inputs, and `tools/` holds the tooling that is neither.
`tests/packaging/test_layout.py` keeps it that way, and `CONTRIBUTING.md`
documents each directory.

## Store Release identity

Every Store Release has one globally unique opaque identifier, `OGS-` plus
five digits, allocated sequentially (ADR 0022). It names the registry
directory and the artifact directory. In the built Store's manifest it is the
`store_id`, and the `release_id` of an Observed-Only release. A release that
completes its own Store keeps `store_id` as the id once completed, and the
completed Store carries `release_id` `<id>-completed`: a new release of the same
Store (ADR 0037, opengwasdb ADR 0011). A two-id Reference-Completed child
(ADR 0007) is the exception: its id is the `release_id`, and the `store_id` is
its parent's. There is no Store Family tier: the `OGS-` id is the only
identifier, and access posture survives as descriptive `release.yaml` metadata
(ADR 0028).

Identifiers are opaque so that metadata cannot be stuffed into them and go
stale, and so the generated master list is the only way to find a release --
which makes that list load-bearing rather than documentation. Human legibility
comes from each release's `label` and from generated `by-label/` symlinks;
nothing resolves a release by label.

## Release Bundles

```text
stores/<store-id>/
  release.yaml      identity, label, status, lineage, provenance
  build.yaml        the recipe: an opengwasdb subcommand and its flags
  analyses.tsv      membership; opengwasdb owns the schema
  validation.yaml   evidence, written back by the run
```

`build.yaml` names an `opengwasdb` CLI subcommand, never a Python entry point,
and its `options` keys are `opengwasdb` flag names passed through verbatim --
the registry never acquires a mirrored copy of a parameter schema that would
drift.

The repository stores metadata and small reports only. Store artifacts, source
data, large logs, and large benchmark outputs live outside it.

## External Artifacts

A Store Release's artifact path is a pure function of its identifier, so
resolving a parent Store from `derived_from` needs no registry lookup:

```text
<artifact-root>/<store-id>/
  source/                   acquired or filtered source files
  work/                     checkpoints, scratch, logs
  records/<step>.json       one per executed step
  store.opengwasdb          the Store Release
  store.opengwasdb.partial  transient staged destination
  publication.json          transient: a publication in progress
  replaced/<UTC>/           a release a forced run replaced, kept until a person deletes it;
                            a completion phase's keeps only the records (ADR 0037)
<artifact-root>/by-label/   generated symlinks
```

The canonical artifact root is `/data/opengwasdb/stores-0.4.0`, resolving built
releases to `/data/opengwasdb/stores-0.4.0/<OGS-ID>/store.opengwasdb` with sibling
`.partial`, `records/`, `logs/`, and artifact-side `by-label/` symlinks under
`/data/opengwasdb/stores-0.4.0/by-label/`. It holds the format-0.4.0 Store
Releases and copies of the Stores outside #566's priority set (#602). The
previous root, `/data/opengwasdb/stores`, is kept unchanged as the rollback and
the 0.3.0 archive. No Release Record was rewritten: the stage-1 Stores' records
were written in the new root and name `/data/opengwasdb/stores-0.4.0`, and the 7
copied Stores' records name `/data/opengwasdb/stores`, where they were written.

The root is deployment configuration, not part of a Release Bundle. It
resolves, highest precedence first, from a workflow `--config artifact_root=`,
the `OPENGWASDB_ARTIFACT_ROOT` environment variable, the repository's
`ogstores.yaml`, then the built-in default above. One immutable bundle can
therefore be built on CI, a laptop, or the production host without editing it.

## Pipeline Execution and Preflight

- **Workflow tests (`tests/workflow/`) are fixture-scale**: they validate the Snakemake DAG, command-line assembly, staged `.partial` transactions, publication gating, and crash recovery using synthetic test bundles.
- **Production builds require source/reference preflight**: real releases cannot build without their configured inputs (e.g. GWAS Catalog files, LD reference panels, frequency tables) present on disk.
- **The all-seven release pipeline command**:
  ```sh
  pixi run release OGS-00001 OGS-00002 OGS-00003 OGS-00004 OGS-00005 OGS-00006 OGS-00007
  ```
  This command is recorded for production operations but **must not be run** until configured source and reference inputs exist on the host filesystem.
- **Publishing a rewritten release** (#533, ADR 0043): a 0.3.0 release that `opengwasdb rewrite-release` staged beside a published 0.2.x one is published with one command. This is how OGS-00011 (#499) and the converted Dense Stores (#525) replace their 0.2.x releases. Run the rewrite under `/usr/bin/time -v`, keeping its command, log, time report, UTC start and end, and exit code as `<prefix>.cmd`, `.log`, `.time`, `.start`, `.end` and `.exit`, then:
  ```sh
  pixi run publish-rewrite OGS-00015 \
      --staged /data/opengwasdb/stores/OGS-00015/store.opengwasdb.0.3.0 \
      --evidence <prefix>
  ```
  The command validates the staged release and refuses an error, and any warning other than a deviation the conversion records. Otherwise it archives the 0.2.x release under `replaced/<UTC>/` and writes `validation.yaml`. A second run does nothing. Then run `pixi run index` and commit the bundle's `validation.yaml`.

## Worked example

```text
stores/OGS-00003/                  finngen-r13 / r13-pilot-20, dense observed-only
resources/generators/finngen-r13/  its release configs and reviewed inputs
```

`stores/README.md` describes the registry and lists the Trial Store Releases.
Since #252 `stores/` is the only home for a Release Bundle: the family-first
archive that sat beside it is gone, every bundle it held was either registered
under its own OGS id or retired, and git history keeps the retired ones.

## Licence

GPL-3.0-only. See [LICENSE](./LICENSE). Copyright © University of Bristol.
Contributions from outside the University of Bristol need a signed
[Contributor License Agreement](./CLA.md). Before this change the repository
was under AGPL-3.0.
