# Analysis Catalog

The specification of `pixi run catalog` (#323, epic #313). The decisions behind
it are [ADR 0039](../adr/0039-analysis-catalog.md); the words are
[CONTEXT.md](../../CONTEXT.md)'s. This file is the contract: the command, the
serving decisions, the tables, and the files a rebuild writes.

The catalog is the package `src/analysis_catalog/`. It imports only
`ogstores.bundle` and `ogstores.paths` from `ogstores`, and nothing in
`ogstores` or `manifest_generation` imports it
(`tests/packaging/test_boundary.py`). It reads Release Bundles and the small
per-Analysis `analyses.tsv` of each built Store Release; it never reads a
Store's association payload (ADRs 0023 and 0039, amended by #616).

## The command

```text
pixi run catalog [--registry stores] [--artifact-root PATH] [--stage]
```

- `--registry` is the directory of Release Bundles; it defaults to `stores/` of
  the checkout.
- The Artifact Root resolves as `ogstores.paths.artifact_root` does:
  `--artifact-root`, then `OPENGWASDB_ARTIFACT_ROOT`, then `ogstores.yaml`.
  This chooses where the Catalog is published. The Store Root it reads is the
  unoverridden `ogstores.paths.artifact_root()` deployment configuration, so
  `pixi run catalog --artifact-root <scratch>` reads the deployment's built
  Stores without writing beside them. A direct `build_catalog` call instead
  defaults `store_root` to its output root, which keeps fixture builds isolated.
  Under `--stage`, the staged Artifact Root is also the Store Root.
- It refuses to build, and writes nothing, when the registry, or the Licence
  Tables beside it (`resources/annotations/licences/`, #647), have uncommitted
  or untracked changes, because the commit it records would then be false. A registry that is not a git repository (a test
  fixture) records a `NULL` commit.
- Run `pixi run silhouettes` first: it reads only Stores that changed since, some minutes for a large one. It takes
  `--stage` for a staged Artifact Root, as below.
- Run it on the host after a merge to `main`, from a dedicated clean checkout of
  `origin/main`, not a shared working checkout. It prints each registered Store
  Release's decision, the version, and whether it published, moved `current`, or
  was a no-op. **This supersedes ADR 0039's Trigger**, which names `origin/dev`:
  every merge lands on `main` (opengwas/opengwasdb-stores#386), so `dev` will
  not exist. The rest of the ADR stands, and it is left unedited because it is
  the record of what was decided when `dev` was the integration branch.

### Staged publication

For side-by-side releases (#567), pass `--stage`, the absolute
`--registry <staged-checkout>/stores` and `--artifact-root <staged-root>`.
Set `OPENGWASDB_SERVING_ARTIFACT_ROOT` and
`OPENGWASDB_SERVING_REGISTRY_ROOT` as for
[Store Release Build](store-release-workflow.md#staging-beside-the-serving-artifact-root).
The publisher checks isolation before building. Both staged paths must resolve
away from the serving locations, and the staged `catalog/` and
`catalog/versions/` must be local directories. The builder refuses serving
aliases into the staged Catalog or registry and hard-linked files in the
staged Catalog tree. Version directories must be
real directories, including a cached version selected on retry. An existing
staged `current` must name a version under those local `versions/`.
Direct callers use `build_catalog(registry, artifact_root, staged=True)`
for the same checks.

The same writer hashes the staged Release Bundles and Validation Records,
publishes the version under `<staged-root>/catalog/versions/<version>/`, and
moves only `<staged-root>/catalog/current`. It compares versions within that
root. The built-in summary renderer uses scratch space inside the staged
`.partial` version and sets Quarto's `TMPDIR`, `TMP`, `TEMP` and
`XDG_CACHE_HOME` there. Quarto's Sass cache is removed with the scratch
directory.
A retry reuses a finished version or rebuilds a leftover `.partial` in the
staged root. The serving deployment keeps its existing Catalog Root and
Store Root during preparation. The
[cutover and rollback runbook](../staged-release-cutover.md) describes how to
activate the staged pair.

## Decisions

Every registered Store Release (each `OGS-xxxxx` directory of the registry) gets
one decision and a reason, in `selection`. The first rule that applies decides:

| # | Fact | Decision | Reason |
|---|---|---|---|
| 1 | bundle.check() returns errors | `refused` | `bundle.check() failed: ` and the errors |
| 2 | Trial Store Release | `excluded` | `Trial Store Release` |
| 3 | Access Posture is embargoed | `excluded` | `Access Posture is embargoed` |
| 4 | Release Status is candidate, accepted or built | `excluded` | `Release Status is <status>, not validated` |
| 5 | Release Status is superseded or withdrawn, and the Validation Record is not passed or passed_with_warnings | `excluded` | `retired before validation` |
| 6 | Release Status is validated, and Access Posture is neither public nor controlled | `refused` | `Access Posture is <value>; a listed Store is public or controlled` |
| 7 | Release Status is validated, superseded or withdrawn, and observed.n_analyses is missing or not an integer | `refused` | `Validation Record has no integer observed.n_analyses` |
| 8 | the admitted Release Manifest count differs from observed.n_analyses | `refused` | `Release Manifest admits <n> Analyses but the Validation Record's observed.n_analyses is <m>` |
| 9 | an input value cannot be stored exactly, or check() tolerates ':' in an analysis_id under #319 | `refused` | `analyses.tsv row '<analysis_id>': <column> '<value>' is not an integer` (or `Store analyses.tsv row ...`, `a finite number`, and so on), or `the Release Manifest carries analysis_id values containing ':' (<n>), tolerated by bundle.check() under #319` |
| 10 | Release Status is superseded or withdrawn | `placeholder` | `Release Status is <status>: kept as placeholder rows, not listed` |
| 11 | Release Status is validated | `listed` | `Release Status is validated, Access Posture is <public or controlled>` |

The Fact and Decision columns are `analysis_catalog.policy.RULES` verbatim and in
order, which `decide` implements,
`catalog_meta.serving_policy` records, `report.md` quotes when nothing is listed,
and `tests/catalog/test_catalog.py` checks this table and ADR 0039's list against.

- A refused Store does not stop the build; the other Stores are decided on
  their own.
- `check()` runs first because `Bundle.trial` raises on a malformed `trial`.
- A placeholder Store passes the same count and type checks as a listed one
  (rules 7 to 9), and a failure refuses it, so a refused retired Store is not
  resolvable. A retired Trial Store Release or `embargoed` Store is excluded by
  rules 2 and 3 first, and never becomes a placeholder.
- A retired release that never passed validation was never served, so it is
  excluded (rule 5), not refused, and has no rows. That is every retired release
  whose Validation Record is missing or not `passed` or `passed_with_warnings`:
  `check()` does not require a record of a retired release, and a candidate or
  accepted one that was retired has null counts. A retired release that did pass
  but has no `observed.n_analyses` is refused by rule 7, as a `validated` one is.
- `check()` reads `superseded_by` only on a `superseded` release (it refuses it
  on any other status), so the catalog reads it through `Bundle.superseded_by` and
  has no rule of its own for a withdrawn one.
- A `n_associations` below `0` refuses the Store, as `register` refuses it.
- The one exception is the schema's own absence marker: a literal `NaN` in
  `info_score_threshold` ("unavailable") or `maf_threshold` ("no MAF filter")
  is `NULL` (`docs/release-metadata-schema.md`), distinct from `0`, which stays
  `0.0`. Reading the marker is not a coercion; in any other numeric column
  `NaN` refuses the Store.
- A value is never coerced or rounded: an integer outside SQLite's signed 64
  bits, a `NaN` or infinity, and a finite nonzero real that would become `0.0`
  or `inf` each refuse the Store, naming the Analysis, column and value. A bad
  cell never stops the build.
- A value is never coerced: a non-numeric cell in a numeric column refuses its
  Store, naming the Analysis and the column.

## Tables

One SQLite file, `catalog.sqlite`, built in one transaction into a fresh file,
one Store at a time: a Store's rows are inserted as its decision is made, and a
Store refused on a value in its rows is rolled back whole. Manifest-row memory
is set by the largest single Store's manifest, plus the built Stores' small
metadata snapshots; no association payload is loaded.
The columns and their types are `src/analysis_catalog/columns.py`.

- **`ld_resources`**: exactly the rows of `ld-resources.tsv`: one per record of
  the LD Store Registry (`<registry>/ld/`) and one per ancestry of each LD panel
  declared under `resources/reference-resources/` (`ld_registry.index.resource_rows`,
  `docs/spec/ld-store-registry.md`, ADR 0042), in the
  registry's columns (`ld_registry.rows.COLUMNS`) and in their order. The
  values are `ld_registry.rows.ld_values`' typed values: whole numbers are
  `INTEGER`, `t_far` and `t_partner` are `REAL`, the rest `TEXT`, and a value a
  record does not hold is `NULL`, never `0` or `''`. `default` is `1` for the
  record that declares itself its ancestry's default, `NULL` otherwise.
  `access_posture` is every row's `public`, `controlled` or `embargoed`, never
  `NULL` (#552). A panel declaration that says `unlisted` gives no row (#576).
  `default` is an SQL keyword, so a consumer writes it quoted:
  `WHERE ancestry = ? AND "default" = 1`; a bare `default = 1` is a syntax
  error. At most one `served` record per ancestry is the default across all
  kinds, so a consumer choosing an LD Store also filters on `kind`. The
  table is `WITHOUT ROWID`, clustered by `ld_id`, so a lookup reads no separate
  key index (ADR 0041). The catalog never parses `ld-resources.tsv`. A record
  that breaks the LD Store Registry's spec, or any other file in `<registry>/ld/`,
  refuses the build before anything is written, naming the record; so does an
  `ld_panel` declaration the registry cannot list, or an id a panel and a
  record both claim. A count a panel declaration does not hold is `NULL`.
- **`stores`**: one row per **listed or placeholder** Store Release, with the
  columns of epic #313. `superseded_by` is the successor's Store id for a
  superseded Store and `NULL` for a withdrawn one (`check()` refuses a
  `superseded_by` on any other status). A Store that is excluded or refused has no row, so nothing excluded is
  discoverable here; `selection` is where it is accounted for.
  Facts come from `release.yaml` (`label`, `description`, `status`,
  `superseded_by`, `access_posture`, `source_snapshot_id`, `accepted_at`,
  `notes`, and `association_coverage`), `build.yaml` (`layout`) and
  `validation.yaml` (`validated_at`,
  `build_environment.opengwasdb_version`, the engine that wrote the Store,
  and from `observed`: `n_analyses`,
  `n_variants`, `n_associations`, `store_bytes`, `has_hm3`, `has_rho`,
  `n_top_hits`, `format_version`, `reference_assembly`, and `release_id`).
  `completion_state` is the state of the Store users can query, the one
  `register` recorded as `observed.completion_state`, read by the same rule as
  `stores.tsv` (`ogstores.bundle.published_completion_state`, #307). It is never
  `build.yaml`'s declaration: a release that completes its own Store declares
  `reference_completed` from the start while its Observed-Only Store is served
  (ADR 0037), so the declaration would describe a Store that does not yet exist
  beside counts from the one that does (stores#611). A record whose state
  contradicts its bundle, or is not a documented state, refuses the Store.
  `release_id` is the release the Validation Record served, so a reader pinned
  to a catalog version can tell its release from a later one and refuse rather
  than read it (`ogstores.release_identity.read_pinned`, which holds that Store still while it is read, #627). `ogstores.bundle.registered_release_id` reads it, inside the catalog's import surface: `observed.release_id`, else the record's
  rewrite, Increment or addition id; a record from before #627 that states
  none has it implied by `observed.completion_state` (`<id>-completed` for a
  release that completed its own Store, `<id>` otherwise). Readers outside
  this repository that pin a catalog version (the OpenGWAS API and its query
  clients) need to pin `(store_id, release_id)` and refuse another release;
  that change is theirs to make. It is `NULL` for a Store whose record served nothing. `has_hm3` and
  `has_rho` are `1`, `0`, or `NULL` when the record does not say (`CHECK (... IN (0, 1))`, which admits `NULL`), and
  `n_top_hits` is the record's threshold-to-count mapping as compact JSON
  `TEXT`, `NULL` until opengwas/opengwasdb#488 reports the counts (#502). A
  flag that is not a boolean, or counts that are not a mapping, refuse the
  Store. `reference_assembly` is opengwasdb's value stored as
  reported, and `NULL` while a record lacks it (opengwasdb#294).
  `format_version` is the Store's own stamp, so a Store built from opengwasdb
  0.2.3 on (format `0.2.3`, opengwasdb#338, ADR 0068) is one whose
  `analyses.tsv` carries `n_missing_se_out_of_range` and which holds no SE above
  65,504, hence no `+inf` SE; an earlier stamp says neither. The catalog does not
  carry the count: it is a column of the Store's own `analyses.tsv`.
  The same holds for the five `effect_consistency*` columns opengwasdb#510 added
  to a Store's `analyses.tsv` (`effect_consistency`, `effect_consistency_reason`,
  `effect_consistency_median_abs_delta`, `effect_consistency_median_delta`,
  `effect_consistency_n`): they are all present on a Store built since #510 and all
  absent on one built before, `format_version` does not move, and the catalog
  carries the first two only (#424), none of the scan counts opengwasdb ADR 0124 added beside
  them; of that ADR's columns it carries `se_from_p_value` only, below. A Store that recorded `refused` fails `validate`
  (`effect_consistency.evidence`) and is never registered, so no catalog row
  says it. `p_value_test` is a bundle column, not a Store one, and is not served.
  `opengwasdb_version` names one engine even when a later step of the phase ran
  under a newer one of the same Store format; the Validation Record's
  `build_environment.engines` lists them all, and the catalog does not carry
  that list (#410).
  `association_coverage` is the release's own declaration, in the one vocabulary
  of ADR 0040 (`gwas`, `cis`, `cis_and_signals`, `signals_only`), never the
  Validation Record's `observed` value: opengwasdb#298 makes coverage a build
  input, so the bundle states it. It is never `NULL` for a registered bundle,
  because `bundle.check()` requires it. A count that is not an integer refuses
  the Store.
- **`analyses`**: one row per admitted Release Manifest row of a listed or
  placeholder Store (ADR 0025: rows not excluded from build), keyed by `id`
  `<store_id>:<analysis_id>`. `status` is the Store Release's Release Status,
  and `listed` is `1` for an Analysis of a listed Store and `0` for a
  placeholder row. A client resolves any identifier by `id`; the successor is
  `stores.superseded_by`.
  A column a bundle lacks, and an empty cell, are `NULL`, never `0` or `''`.
  `sample_size`, `n_cases`, `n_controls` and `trait_bp` are `INTEGER`;
  `original_sd`, `maf_threshold` and `info_score_threshold` are `REAL`.
  Twelve further columns come from the built Store Release's own
  `<store-root>/<store_id>/store.opengwasdb/analyses.tsv`, read once per Store
  Release and joined to the admitted Release Manifest rows by `analysis_id`
  (#616). `completion_observed_maf_floor` (`REAL`) is the smallest MAF among an
  Analysis's observed associations with a usable frequency, as read or derived
  by its reference completion. `completion_n_below_floor_total` (`INTEGER`)
  counts distinct completion targets skipped below that floor, excluding cells
  filled by crossover observations; it is not a count of observations.
  `observed_maf_floor` (`REAL`) is that same observed-frequency minimum recorded
  by an Observed-Only build. `n_loci_5e8` (`INTEGER`) is the Analysis's number
  of clumped loci in its observed 5e-8 Top-Hit tier, and `n_unclumped_5e8`
  (`INTEGER`) is the tier's number of rows left absent or ambiguous by clumping;
  both are NULL for an Analysis that was not clumped. `eaf_source` (`TEXT`) is
  where the Analysis's allele frequencies came from: `study`, or
  `reference_panel` when some or all of them are the LD panel's (opengwasdb ADR
  0123). `se_from_p_value` (`REAL`) is the fraction of the rows its
  effect-consistency scan read with a P value whose SE the build derived from
  that P (opengwasdb ADR 0124); the scan's own counts stay in the Store (#643).
  `effect_unit`, `effect_type`, `effect_exposure`, `effect_exposure_unit` and
  `effect_derivation` (all `TEXT`) are what the effect means beyond its scale (ADR 0047,
  opengwasdb ADR 0128). NULL is not known, never `additive` or `direct`, and no listing or
  count leaves an Analysis out for them. `outcome_type` is NULL for `source_units`, which may
  be a yes/no trait analysed as 0/1.
  `n_hits_5e8`, `n_hits_5e6` and `n_hits_5e4` (`INTEGER`) are every association at
  or below each threshold, imputed ones included and unclumped, beside `n_loci_5e8`,
  which clumps observed associations alone. `completion_n_imputed_total` (`INTEGER`)
  is the associations Reference Completion filled in, NULL in an Observed-Only Store.
  Stores built before any of these leave it NULL. An Observed-Only Store has no completion
  measurements, and older Stores may lack `observed_maf_floor` or either clump
  count column. A missing Store table, column, row or empty cell is `NULL`,
  never `0`, `''`, or a value substituted from the Release Manifest. When the
  Store path now holds another `release_id`, its measurements are likewise
  absent for this registered release: the Catalog never relabels a later
  physical release's values under the earlier one (#627). The registered release is read
  by the same reader as the Store row's `release_id` (`bundle.record_release_ids`), so a
  correction that carries an older Increment's history keeps its measurements (#643). A present malformed
  value refuses the whole Store under decision rule 9.
  `sample_size_scope` is a Release Manifest column that the build decides. The
  generator emits `analysis_level` for every row, and the engine marks an
  Analysis `variant_level` when it stores that Analysis's per-variant N
  (opengwasdb ADR 0117). So when the registered release's own table has the
  column, its cell replaces the manifest's, and an empty cell is `NULL`. A
  value other than `analysis_level` or `variant_level` refuses the Store. A
  table without the column, or a path that now holds another release, leaves
  the manifest's value (#618). Before this, the catalogue listed all 3,317
  OGS-00011 Analyses as `analysis_level`, against 955 `variant_level` on disk. For each Store the
  builder pins its directory once and reads `manifest.json` and `analyses.tsv`
  into one in-memory snapshot; hashing, the identity check and parsing all use
  those same bytes. A concurrently changed or unreadable snapshot is retried
  once, then refuses that Store with `cannot read a consistent metadata
  snapshot ... after one retry` rather than mixing release generations. A
  missing live Store is unstable, not absence, when `publication.json` or its
  `.backup` exists, or when an earlier read in this build detected a change;
  this covers registration's `store-set-aside` gap. A genuinely absent Store
  with no pending marker, backup or detected change still has NULL
  measurements.
  `license` is the Release Manifest's cell unless a Licence Table beside the
  registry (`<registry>/../resources/annotations/licences/`, `ogstores.licences`,
  #647) holds the row's study (its `source_analysis_id`, else its `analysis_id`)
  and the cell is that table's collection-wide blanket text (`collections.tsv`'s
  `blanket_license`, `EBI GWAS Catalog terms of use` for the GWAS Catalog) or
  empty: then it is the study's licence from the table. `license_source` says
  which: `analyses.tsv` or `licence_table`, and `NULL` with no licence.
  `license_commercial_use` (`yes`, `no` or `unclear`) is the table's for the
  licence shown, and `NULL` where no table row describes it: a cell that is
  neither the blanket text nor the study's licence keeps its own text, with no
  commercial use. The tables' files are version inputs, a table that cannot
  be read refuses the build, and uncommitted changes to them refuse it as the
  registry's own do (the recorded `registry_commit` must describe them). So
  published rows show the study's licence before
  their own cells are corrected, and the Data API, which returns each
  `listed_analyses` row whole, carries both columns with no change of its own.
  `analysis_label` falls back to `source_label`, and `label_from_source` is `1`
  on a row where it did (the manifest had no `analysis_label`), `0` otherwise.
  Two optional Description Tables beside the registry
  (`<registry>/../resources/annotations/descriptions/`, `analysis_catalog.descriptions`),
  keyed by `store_id` and `analysis_id`, then say what the bundle does not yet.
  `labels.tsv` (#698) replaces a published label that leaves out the sex, an
  adjustment or who was studied; `label_source` is `description_table` on such a
  row, `analyses.tsv` on any other with a label, and `label_from_source` is `0`
  on it. `source_label` keeps the source's text. `ancestry.tsv` (#696) gives
  `ancestry_groups`, the groups the source records for a study that is not of its
  Assigned Ancestry alone, and `assigned_ancestry_share`, the share of its
  participants recorded as that ancestry (`NULL` where the source does not say;
  people whose ancestry was not reported count in the total). `NULL`
  `ancestry_groups` means that no mixture is recorded, not that there is none.
  A row that no longer fits refuses the whole build, so the served version stays:
  its Analysis is not in the Store, its label is neither the one it replaces nor
  the new one, or its Assigned Ancestry has changed. A label the bundle already
  carries is no error: its `label_source` is `analyses.tsv`, and the row can go.
  The tables are version inputs, and uncommitted changes to them refuse the
  build, as for the Licence Tables.
  `year` and `year_kind` (#424) come from the Year Tables beside the registry
  (`<registry>/../resources/annotations/years/`, `analysis_catalog.years`), as no
  Store or bundle records a date. `published` is the year PubMed gives the row's
  `publication_pmid` (`publications.tsv`). A row without a PubMed ID takes the year
  its source's record gives the study (`recorded`, `studies.tsv`), else the year
  the source released the collection (`released`, `releases.tsv`, by Store and the
  start of the `analysis_id`). It is never the year the Analysis was run. Both are
  `NULL` when the year is not known, which includes a paper the table lacks:
  `pixi run publication-years` adds those. For a listed or placeholder Store, a study
  row whose Analysis is not in it or a release row that fits none of its Analyses
  refuses the build; so does a row of a Store the registry does not hold. The tables are version inputs, and uncommitted changes refuse it too.
  `ancestry_prop_AFR`, `_AMR`, `_EAS`, `_EUR`, `_MID`, `_NAF` and `_SAS` (#424) are the
  shares of ancestry that ancestry assignment fitted the Analysis's allele frequencies as
  (`analysis_catalog.ancestry_estimates`). They total 1, to rounding, or are all `NULL`. They are not
  shares of participants (`assigned_ancestry_share` is), and a small one can be error in the fit. They come from
  the bundle's `sidecars/ancestry.tsv`, or, where a bundle has none, from
  `<registry>/../resources/annotations/ancestry/estimates.tsv`. They are `NULL` where no frequencies were
  fitted, where the fit failed a gate that says it is unsound, and where the sidecar's Assigned Ancestry is not
  the manifest's. For a listed or placeholder Store, rows in both places, or a table row whose Analysis or Store has gone or whose Assigned Ancestry has changed,
  refuses the build. The table is a version input, and uncommitted changes refuse it too.
  `corrections` (#424) is the codes of what was corrected in the Analysis, space-separated
  (`analysis_catalog.corrections`): the repair of its source file (`sidecars/source_repairs.tsv`), then the basis
  of each published effect-scale correction, oldest first (the Validation Record's `effect_scale_corrections`). A
  row an Increment published after a correction is its own, so that correction is not listed for it, nor does it
  give its `effect_scale_note` (`ogstores.bundle.governing_rescales`). A
  reviewed table under `corrections/` is not read, as it may not be published yet. `lifted_from` is `GRCh37` where
  the source gave its positions on that build, by the manifest's `source_assembly`, else its `source_genome_build`, or a row of
  `sidecars/source_lifts.tsv`. `NULL` in either says that none is recorded, not that the source had no fault.
  `eaf_orientation`, `effect_consistency`, `effect_consistency_reason` and `completion_median_pearson_r` are the
  built Store's own (opengwasdb store-format §9.1, §9.2, §7a). `unverified` and `skipped` are checks that could not be
  made, and are never to be shown as passes. The last is how well Reference Completion's model fits the observed
  Z-scores it was fitted to, not its accuracy on variants it has not seen.
  Build internals
  (`source_file`, checksums, `inclusion_reason`, `exclude_from_build`,
  `analysis_index`) are not carried.
- **`exclusions`** (#424): `store_id`, `reason`, `n_analyses`: how many Analyses each listed Store left out, by the
  reason its `sidecars/exclusions.tsv` gives. Only Analyses the manifest excludes are counted. A Store with no such sidecar has no row, which does not say that it
  left none out.
- **`imputation_quality`** (#424): `id`, `maf_from`, `maf_to`, `n`, `r2_mean`, `r2_p5`, `r2_p25`, `r2_p50`, `r2_p75`,
  `r2_p95`: an Analysis's imputed associations in one band of the LD Reference Panel's minor allele frequency
  (`analysis_catalog.imputation`), a row for each band that has any, with the mean and percentiles of their
  `r2_pred` Scores. A score is predicted from the panel, not tested on measured values. `pixi run silhouettes`
  reads the whole `r2_pred` plane into `<artifact-root>/catalog/silhouettes/<store_id>.imputation.npz`, on the terms of
  the silhouettes file below, and refuses a Store whose scores are not as many as its `completion_n_imputed_total`.
  A Store that counts nothing imputed has no file and no row.
- **`coverage`** (#424): `id`, `blocks_checked`, `blocks_in_gaps`, `uneven`, a row for each Analysis of a Store that
  covers the genome (`association_coverage` of `gwas`), with or without a gap; and **`coverage_gaps`**: `id`, `chromosome`, `start_mb`,
  `end_mb` (GRCh38, the end not included), a row for each gap. A gap is 3 or more 1 Mb blocks in a row that each hold
  under 5% of the observed associations expected there; `blocks_checked` counts those
  where 20 or more are expected, as fewer could be chance; `uneven` is an Analysis whose associations are mostly in few
  regions (`analysis_catalog.coverage` has the whole rule). Chromosome X, centromeres and blocks that genome-wide Stores do not normally
  cover are not checked. No association in a gap is not evidence that there is none, and no imputed value there can be compared with an
  observed one. `pixi run silhouettes` counts the observed associations from the Z and `r2_pred` planes into
  `<artifact-root>/catalog/silhouettes/<store_id>.coverage.npz`, on the terms of the file below, which takes its
  `n_observed` from them. The blocks are `resources/annotations/coverage/blocks.tsv`.
- **`silhouettes`** (#424): `id`, `bins`, `leads`: an Analysis's Manhattan silhouette, one
  byte for each 6 Mb slice of chromosomes 1 to 22 and X (GRCh38), each column zlib-compressed.
  `catalog_meta`'s `silhouette_layout` (JSON) gives the slices of each chromosome
  and how a byte maps to a height (`analysis_catalog.silhouettes`). A byte of `bins` is the
  strongest association in its slice, observed or imputed; 0 is none at
  P ≤ 5e-4, or none held there. A byte of `leads` is how many Clump Leads (P ≤ 5e-8, observed
  only) lie there, 255 for more; the command refuses a Store where an Analysis's do not total its `n_loci_5e8`. A table of its own, as the Data API returns each
  `listed_analyses` row whole. The builder opens no Store: `pixi run silhouettes`
  reads each built Store's loosest Top-Hit tier, and the Clumps of its strictest, into
  `<artifact-root>/catalog/silhouettes/<store_id>.npz`, and a file is used only
  while the Store's `manifest.json` and `analyses.tsv` are the ones it was read
  with and its `release_id` the registered one. Without one the Store's Analyses have no row,
  and the command says which Stores lack them; a file that cannot be read refuses
  the build. A cis-only Store has none.
  The same file fills `analyses.n_observed` (`INTEGER`), for cis-only Stores too: the associations each
  Analysis holds less its `completion_n_imputed_total`. No Store records that count, so the command reads the
  whole Z plane for it. `NULL` is not counted yet, never none. `stores.completion_panel` is the `ld_id` in
  `ld_resources` of the LD Panel the Store's manifest says it was completed against.
- **`selection`**: `store_id`, `decision`, `reason`, for every registered Store
  Release.
- **`catalog_meta`**: `key`, `value`: `version`, `built_at`, `registry_commit`
  (`NULL` outside git), `builder_version`, and `serving_policy` (the rules above,
  as a JSON list).

### Summary report (#325)

Each new version carries `summary.html`, rendered from
`docs/reports/analysis-catalog-summary.qmd` after the version's other files are
written and before `current` moves. A render failure fails the rebuild: the
`.partial` version is removed and `current` stays. A no-op rebuild renders
nothing. The report opens `catalog.sqlite` read-only and reads the version's
`changes.tsv`; it recomputes nothing from the bundles. A total over Stores is
`unknown (k of n Stores report it)` whenever any listed Store has a `NULL`, and
is never a partial sum. An empty catalog renders and says so.

Rendering needs Quarto and R beside the builder, so the operator runs
`pixi run catalog`, which runs in the `dev` environment (the task's
`default-environment`) and uses that environment's own Quarto, refusing before it
builds anything when none is active. `pixi run -e dev catalog-summary-smoke` renders the report against a fixture catalog
(`tests/catalog/smoke_summary.py`).

### Listing, types, counts, search and indexes (#324)

**One way to list.** `listed_analyses` is the view
`SELECT * FROM analyses WHERE listed = 1`. A listing, a keyset page, a region
lookup all read it, and every index below is a partial index
`WHERE listed = 1`, which SQLite uses through the view. A search joins
`analyses` by rowid, because the full-text index holds listed rows only. A
placeholder row is reached only by `id` (or `store_id`) on `analyses`.

**Analysis type and ancestry category** are three columns of `analyses`, derived
once at build (`analysis_catalog.policy.outcome_type`, `trait_class` and
`ancestry_category`):

- `outcome_type`: `binary` when `sample_size_kind` is `case_control` or
  `stored_effect_scale` is `log_or` (#324), so
  (`sd`, `case_control`) and (`log_hazard`, `case_control`) are binary;
  `continuous` for (`sd`, `total`) and every other (`sd`, sample size kind)
  the contract defines but `case_control`, such as (`sd`, `variant_level`)
  (#362), because an SD effect is standardised whatever the sample size's
  granularity; `NULL` otherwise, including a blank. Never a guess.
  An Analysis an effect-scale correction divided by the SD its own SEs imply
  (`divide_sd`, opengwasdb ADR 0122; OGS-00009's ordered and count traits) is
  `continuous`. Its row reads `stored_effect_scale` `sd`, `original_sd_method`
  `estimated_from_source_maf` and `original_effect_scale` the unit its source
  measured it in ("ordered category code"): per SD, estimated from the study's
  SEs, never the trait's own SD. Its `effect_scale_note` says so in those words,
  "per SD, estimated from the study's SEs", taken from the correction the
  Validation Record's `effect_scale_corrections` records as its latest
  (`analysis_catalog.policy.effect_scale_notes`), not from its cells, which
  another Analysis can share. An Analysis read from a copy that `z_to_beta`
  repaired (ADR 0046 §9; OGS-00032's Z-score files) says "per SD, estimated
  from Z-scores", from the bundle's `sidecars/source_repairs.tsv` row for it,
  which holds the rows as they stand; an Increment's Release Erratum that
  replaces one must say it in those words too. Every other row's
  `effect_scale_note` is `NULL`; a malformed `effect_scale_corrections` refuses
  the Store.
- `trait_class`: `molecular` when any of `context`, `tissue` or `trait_chr` is
  set, `phenotype` otherwise. A Store whose bundle lacks the three columns is
  `phenotype`.
- `ancestry_category`: `assigned_ancestry` when set; `META` when it is empty and
  `source_ancestry_label` is exactly `META`; `NULL` (unassigned) otherwise. The
  Assigned Ancestry vocabulary is unchanged: `META` is the catalog's category,
  never a stored Assigned Ancestry.

**Counts** are the table `counts (dimension, value, n_analyses)`, computed at
build over listed Analyses only. The dimensions are `store`, `ancestry`
(`ancestry_category`), `tissue`, `effect_scale` (`stored_effect_scale`),
`outcome_type`, `trait_class` and `coverage` (the Store Release's declared
`association_coverage`, never relabelled). A `NULL` `value` is a
category of its own, and so is `META`; any other value is counted as it
stands. Each dimension sums to the number of listed Analyses.

**Search** is the FTS5 table `analysis_search` over `analysis_label`,
`trait_ontology_label`, `consortium`, `first_author`, `analysis_id` and
`source_analysis_id`, external-content on the view `listed_search_content`
(listed rows, exposing the `analyses` rowid), so `rebuild` and
`integrity-check` agree with what is indexed and a placeholder row is never in
it. An ID is found by its own text: `GCST90476024`, or `"ukb-b-10001"` as a
phrase, since the tokenizer splits it at the hyphens (#452). **The two IDs
supersede ADR 0039's list** of what the full-text index covers (ADR 0041). It
joins by rowid:

```sql
SELECT a.* FROM analysis_search s JOIN analyses a ON a.rowid = s.rowid
WHERE analysis_search MATCH ? ORDER BY rank LIMIT ?
```

**Indexes** (all partial, `WHERE listed = 1`): `(id)`; `(col, id)` for each
sortable column `store_id`, `analysis_label`, `trait_ontology_label`,
`assigned_ancestry`, `tissue`, `stored_effect_scale`, `sample_size` and the
derived `ancestry_category`, `outcome_type` and `trait_class` (the columns of the
website table and its filters, user stories 2 and 3 of epic
[#313](https://github.com/opengwas/opengwasdb-stores/issues/313)); and
`(trait_chr, trait_bp, id)` for region lookups. `ORDER BY col, id LIMIT n` and
`WHERE (col, id) > (?, ?) ORDER BY col, id LIMIT n` use them. A row-value
comparison is never true for a `NULL` `col`, so a cursor over a nullable
column pages its `NULL` rows first with `col IS NULL AND id > ?`, then the rest
with the row-value form.

### Built for reading over HTTP (#452, ADR 0041)

opengwas.io's Data page reads `catalog.sqlite` in the browser over HTTP range
requests (opengwasdb-website decision 13). Every request is a round trip, so
the file is laid out to need few of them:

- **32 KB pages** (`PRAGMA page_size = 32768`, set before the first table).
- **Two covering indexes** for the Data page's default listings, partial
  `WHERE listed = 1`. Each holds every column of the page's results table
  (`id`, `store_id`, `analysis_label`, `ancestry_category`, `sample_size`,
  `trait_class`, `outcome_type`, `tissue`), so a page of results is read from
  the index alone:
  - `analyses_browse_by_label` on `(analysis_label, id, …)`, for
    `ORDER BY analysis_label, id`;
  - `analyses_browse_by_sample_size` on `(sample_size DESC, id DESC, …)`, for
    `ORDER BY sample_size DESC, id DESC`, stored largest-first so that order is
    a forward read.

  The names and the results table's columns (`RESULTS_COLUMNS` in
  `columns.py`) are a contract with the website, which asks for the indexes
  with `INDEXED BY` (ADR 0041).
- **One search segment.** FTS5 `optimize` runs after `rebuild`, so a search
  reads one segment rather than several.
- **No free pages.** If merging the search index left any, the database is
  vacuumed once after it is committed, so a reader never fetches dead pages.

## Versions

```text
<artifact-root>/catalog/
  versions/<version>/
    catalog.sqlite
    stores.tsv          the stores table, tab-separated, NULL as an empty cell
    analyses.tsv.gz     the analyses table, the same
    changes.tsv         every added, removed or changed Analysis id (not on a first build)
    report.md           every decision and reason, and the change since the previous version
  current -> versions/<version>
```

- **The version** is the first 16 hex digits of a SHA-256 over exactly these
  inputs, which are everything a decision depends on:
  - the builder's version and the serving policy;
  - the sorted list of registered store ids, so an empty directory changes it;
  - every `*.py` source file of `analysis_catalog`, of `ogstores` (`check()`,
    `Bundle`, `partition_membership`, `LEGACY_ANALYSIS_ID_RELEASES`) and of
    `ld_registry`, and every file under `<registry>/ld/`, so a record change
    gives a new version (#537); the `ld_panel` declarations the panel rows come
    from (not other Reference Resources) are hashed too;
  - the installed opengwasdb, whose reader parses the manifest: its distribution
    version and, when the install records one (`direct_url.json`), its commit;
  - every file of the Licence Tables, the Description Tables and the Year Tables
    beside the registry (#647, #696, #698, #424);
  - each Store's silhouettes, imputation and coverage files, when they are of the Store on disk (#424);
  - the blocks checked for gaps in coverage, with their usual shares (#424);
  - the summary template (`docs/reports/analysis-catalog-summary.qmd`);
  - every file of every registered Release Bundle directory, read in fixed-size
    chunks, and the bytes of every registered Store's pinned metadata snapshot
    (its built `analyses.tsv` and identifying `manifest.json`). The snapshot
    paths are pure functions of the Store id;
    the Store Root itself is not hashed, so identical input bytes at another
    deployment path have the same version (#616).

  Decisions are not hashed: they are a function of those inputs, so the version
  is known before any Release Manifest row is read. It does not include the build
  time or the registry commit.
- **A rebuild whose version exists** reads its recorded `selection` before
  moving `current`. If the read fails, the previous pointer stays in place.
  It reads no Release Manifest row. A successful read moves `current` only
  when it names another version.
- **Publication**: the build is written to `versions/<version>.partial/`,
  renamed to `versions/<version>/`, and `current` is then swapped atomically (a
  temporary symlink, then `os.replace`). A failed build removes its partial
  directory and leaves `current` alone. A `.partial` directory left by a crash
  is replaced by the next build. The database is written with `synchronous =
  OFF`, so before the rename every file of the `.partial` directory and the
  directory itself are fsynced; after it `versions/` is, and after the `current`
  swap `catalog/` is. A host crash cannot leave a torn version, which is
  immutable and so would never be rebuilt.
- **One promotion at a time, forward only** (#619): a build holds
  `catalog/.promotion.lock` (an exclusive `flock`) from reading `current` to
  moving it, so a concurrent build waits for its turn. It reads the registry's
  commit first, so a dirty registry refuses before anything is written. Before
  `current` moves, `publish.require_forward` requires the registry's commit to
  contain the commit the current version records (`git merge-base
  --is-ancestor`). A build from a checkout made before another Store's release
  landed is refused, naming both commits, and `current` stays. Promoting it
  would drop that release from the catalogue. A registry outside git records no
  commit, and nothing is ordered.
- **Retention**: the 5 most recent versions (by `built_at`) are kept; the
  version `current` names is never deleted.
- **`report.md`**: the registered, listed, placeholder, excluded and refused
  counts; a sentence beginning `No Store Release is listed:` when none is; a
  table of every Store Release's decision and reason; and, against the previous
  `current`, `Analyses added`, `Analyses removed` and `Analyses with changed
  metadata` as counts, a sample of 20 ids of each (with the columns that
  changed), and each Store Release whose decision changed. `changes.tsv` holds
  every id with its `change` (`added`, `removed` or `changed`).
