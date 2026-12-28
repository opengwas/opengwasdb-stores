# gwas-catalog-eur-hybrid

Manifest Generation inputs for the EBI GWAS Catalog `hybrid__European` pool:
the `gwas-catalog-ssf` Source Collection's European-ancestry Hybrid Store
Releases (issue #150). Every release here runs through the one shared pipeline
(ADR 0036, #287); this directory holds only its release configs and reviewed
tables.

```text
release-eur-hybrid-full.yaml           OGS-00011's release config (docs/spec/release-config.md)
release-eur-hybrid-pilot-10.yaml       the OGS-00004 case-control Trial Store Release's Selection
release-eur-hybrid-quant-pilot-10.yaml the OGS-00005 quantitative Trial Store Release's Selection
score-declarations.tsv                 reviewed INFO score declarations (derive_score_declarations.py, #176)
maf-filter-exemptions.tsv              reviewed per-Analysis MAF-floor exemptions (#176)
effect-placeholder-exclusions.tsv      reviewed effect-placeholder listing (#285)
frequency-columns.tsv                  reviewed columns holding a study's own frequency under another name (#640)
direction-checks.tsv                   reviewed effect-direction comparisons of panel-filled files (ADR 0046 §8, #640)
effect-scale-screen.tsv                each splice candidate's scale and sample-size screen (ADR 0046 §9, #643, #647)
sample-size-column-exclusions.tsv      files whose n column is not a sample size (#618, #647)
sample-size-overrides.tsv              recorded totals corrected to the file's (#647)
sample-size-confirmations.tsv          flagged sample sizes looked at and left as recorded (#647)
config-full.yaml, config-pilot-10.yaml, config-quant-pilot-10.yaml
                                       pre-#287 configs, kept as the history
                                       OGS-00011, OGS-00004 and OGS-00005 cite.
                                       Epic #232 repointed the two pilots' Dense
                                       axis, and the `generation-*.yaml`
                                       provenance beside them, at the
                                       regenerated gnomAD directory;
                                       config-full.yaml keeps OGS-00011's
                                       until #478
```

## The connectors and the frozen inventory

The Source Collection plugs in through two connector files
([source connectors](../../../docs/spec/source-connectors.md)). Refreshing them
from a new GWAS Catalog release (#491) runs, in order:

```sh
R=/data/opengwasdb/raw/ebi-gwas-catalog
# 1. The release's published-study downloads, kept read-only and checksummed:
#    $R/catalog-releases/<release date>/gwas-catalog-download-{studies,ancestries}-v1.0.3.1.tsv
# 2. The candidate table, curated from that release (no default release):
Rscript src/manifest_generation/providers/gwas_catalog/ebi-studies.r \
  $R/catalog-releases/<date>/gwas-catalog-download-studies-v1.0.3.1.tsv \
  $R/catalog-releases/<date>/gwas-catalog-download-ancestries-v1.0.3.1.tsv <out-dir>
# 3. A download pass over the candidates new to the pool, and a re-acquisition
#    pass for sources EBI replaced, into their own tree so the bytes an earlier
#    snapshot froze stay on disk:
pixi run python3 -m manifest_generation.providers.gwas_catalog.download_ebi_gwas_catalog_eur_hybrid \
  --candidates <out-dir>/store-candidates-analyses.tsv --accessions-file <ids> --manifest <pass.tsv> [--dest <tree>]
# 4. The Acquisition Manifest, overlaying every pass earliest first and retiring
#    the candidates the release no longer lists:
pixi run python3 -m manifest_generation.providers.gwas_catalog.write_acquisition_manifest \
  --pass base=$R/eur-hybrid-download-manifest.tsv \
  --pass retry_transient=$R/eur-hybrid-download-retry-transient-manifest.tsv \
  --pass rescue_upstream_harmonised=$R/eur-hybrid-rescue-upstream-harmonised-manifest.tsv \
  --pass refresh_2026_11_19=$R/eur-hybrid-download-refresh-2026-11-19-manifest.tsv \
  --pass reacquire_changed_upstream=$R/eur-hybrid-download-reacquire-2026-11-20-manifest.tsv \
  --pass repool_557_2026_12_04=$R/eur-hybrid-download-repool-557-2026-12-04-manifest.tsv \
  --retire resources/generators/gwas-catalog-eur-hybrid/acquisition-retirements.tsv \
  --out <dir>/gwas-catalog-ssf-eur-hybrid.acquisition-manifest.tsv
# 5. The Source Metadata Table:
pixi run python3 -m manifest_generation.providers.gwas_catalog.source_metadata_adapter \
  --candidates <out-dir>/store-candidates-analyses.tsv \
  --acquisition-manifest <dir>/gwas-catalog-ssf-eur-hybrid.acquisition-manifest.tsv \
  --out <dir>/gwas-catalog-ssf.source-metadata.tsv
```

`acquisition-retirements.tsv` is a reviewed table (`analysis_id`, `reason`) of
candidates the release no longer lists. An overlay can only add or replace
rows, and the freeze refuses an Acquisition Manifest entry no Analysis claims,
so a candidate that leaves is retired by name, never dropped by silence. The
pass lineage records each one with its reason and last status. Naming an
Analysis no pass covers is refused.

The set written on 2026-11-20 from the GWAS Catalog's 2026-11-19 release is
kept read-only with a `SHA256SUMS` in `$R/connectors/2026-11-20/`. Against
OGS-00011's set (`2026-10-24/`, curated from the 2026-07-10 release) the
`hybrid__European` pool moved from 6,035 to 6,219 candidates, and from 4,783
to 4,886 ready Analyses:

- 187 candidates joined. 186 are new to the catalogue, and one,
  GCST90129505, moved from `hybrid__East-Asian` and was already on disk. 103
  had a harmonised file and were acquired (`refresh_2026_11_19`). EBI's
  harmonised index lists none for the other 84. The pass had no transient
  failure, so no retry pass was needed.
- 3 left: GCST90474644/5/6, which the release no longer lists with full summary
  statistics. None was ready.
- 21 acquired sources had been replaced upstream since September (EBI
  re-harmonised them), and were re-acquired into `$R/reacquired-2026-11-20/`
  (`reacquire_changed_upstream`).
- 117 acquired sources no longer have a harmonised file upstream; EBI's folder
  for each now holds only the submitted file. Their September harmonised copies
  are kept as acquired.
- 4 acquired sources (GCST90002227/32/38/44) answered every probe with HTTP
  403, so whether EBI changed them could not be checked. Their September copies
  are kept.
- For Analyses that were already ready, the catalogue changed some study
  metadata. GCST90627758 and GCST90627773 are now quantitative instead of
  case-control, so they move to the `sd` tier. Five lost about half their
  controls (GCST90011804/08/16/20/21). 279 changed their mapped trait.

`refresh-2026-11-20.tsv` lists each of these by Analysis (`analysis_id`,
`change`, `detail`), for #478's release notes. It is derived from the two
candidate tables, the two inventories, the acquisition passes and the upstream
check.

The reviewed tables were extended to the 124 new or re-acquired sources, each
read whole (#491):
- `p-value-tests.tsv`: #371's scan (stored hits whose source p is above 1e-4,
  lost hits, median Δ) found one more MR-MEGA source, GCST90860792 (98.0% of
  its 57,002 hits; median |Δ| 0.268). Its label says so too. No other source
  has more than 1% false hits or a joint test's pattern, so no new MAF
  threshold override was needed. GCST90726625 is declared `wald_1df` with its
  reason: it is BOLT-LMM, and its source p comes from the non-infinitesimal
  model, which makes it more significant than beta/se on 59,278 of its 154,525
  significant rows. None of its hits is false or lost.
- `effect-placeholder-exclusions.tsv`: 21 new Analyses
  (GCST90838603–GCST90838626) write the #285 placeholder effect.
- `score-declarations.tsv`: re-derived from the new inventory, adding 8.
  The two pilot configs keep `score-declarations-2026-10-24.tsv`, the table
  their Selections were resolved with.
- `maf-filter-exemptions.tsv`: unchanged. No source writes an all-zero
  frequency. Eight new sources (GCST90104678–84 and GCST90129505) write no
  frequency at all. They resolve with no ancestry assigned and no row retained,
  because a missing frequency fails the MAF floor. The release policy then
  excludes them as `no_build_eligible_rows`. That exclusion's detail ("no row
  with a finite effect and positive standard error") and the record's
  `skip_reason: no_source_p_value` both name the wrong cause.

`release-eur-hybrid-full.yaml` names the set written on 2026-12-04, kept
read-only with a `SHA256SUMS` in `$R/connectors/2026-12-04/` (#557). Its
candidate table, `$R/connectors/2026-12-04/store-candidates-analyses.tsv`
(sha256 `95917443e45b3eac4f2bce7090a98339fe70b7d268cfc7c690c99a6799948ed6`), is the same 2026-11-19 release curated by `ebi-studies.r`
at `6c8ec3a9` (#557, PR #562). That revision corrects two things:
- **Ancestry.** `major_group_for_row` drops an `NR` beside a real group, so a
  study whose ancestry reads `European, NR` is European rather than
  Multiple/Mixed. This moves the 89 into the pool.
- **Sample size.** Numberless case and control counts are now read, which
  changes study designs and counts, among them GCST90132314's 181,522 cases.
  It moves no candidate in or out of the pool.

The pool moves from 6,219 to 6,308 candidates and from 4,886 to 4,962 ready
Analyses:

- 89 candidates join `hybrid__European`, none leaves. The
  `repool_557_2026_12_04` pass acquired 76 of them into the mirror (21.4 GB,
  each at the size EBI advertises), GCST90132314 among them. EBI publishes no
  harmonised GRCh38 file for the other 13 (`missing_remote_harmonised_yaml`).
- No existing row of the Acquisition Manifest changes. In the Source Metadata
  Table, 14 Analyses that were already ready get corrected case, control or
  sample counts, and GCST008970, which was never ready, becomes case-control.

`repool-557-2026-12-04.tsv` lists the 89 (`analysis_id`, `change`, `detail`):
each one acquired, with its sha256, or not acquired, with EBI's evidence. #491's
checks, run on each of the 76 read whole, add 17 rows to
`score-declarations.tsv` and nothing to the other reviewed tables:
- the p-value scan finds no false and no lost hit. The largest median |Δ| is
  0.083 (GCST90267390);
- GCST004787 writes its effect in `logor`, which is not a GWAS-SSF spelling,
  and leaves `beta` and `odds_ratio` empty on every row. The reader therefore
  finds no effect, and the Analysis contributes no row. Read as the log-OR,
  `logor` shows no false or lost hit among 2,691 hits (median |Δ| 1e-4);
- no source writes the placeholder effect or an all-zero frequency;
- GCST004131/2/3 write no frequency, so, like the eight above, they fail the
  MAF floor and are not exempted.

`repool-557-2026-12-04-dispositions.tsv` (`analysis_id`, `disposition`,
`reason`, `evidence`) records what the OGS-00011 bundle regenerated from that
inventory did with each of the 89. 72 joined and 4 are excluded as
`no_build_eligible_rows`: GCST004131/2/3 for want of a frequency, and
GCST004787 because its effect is only in `logor`. GCST004787 stays excluded:
as #478 did, it is refused rather than remapped, by the orchestrator's ruling
under the owner's delegation (#557 comment 7427110614). The other 13 were not
acquired. The `evidence` column quotes the bundle's exclusion detail, the
Resolution Record's counts and the `ancestry.tsv` assignment. That bundle
keeps OGS-00011's 0.3.0 resolution (the owner's ruling of 4 Dec 2026), so the
release config's `resolver` block names opengwasdb 0.14.1 and the format-1
gnomAD list, and the run reuses 0.3.0's checkpoint `79e2d2c3…`.

`2026-10-24/` holds OGS-00011's set, and `2026-10-20/` the first set, whose
Source Metadata Table lacks the `source_genome_build` and
`genotyping_technology` sidecar columns (#347); Chen 2023's and Sun 2018's
snapshots still cite it. A later acquisition writes a new dated directory.

A release config whose `source_collection.connectors` names them freezes its
Selection with `pixi run inventory-freeze --config <release config>` (or the
entry point's `freeze` stage) into `resources/inventories/`, and preflights it
with `pixi run preflight --config <release config>`. The full release names
`gwas-catalog-ssf-eur-hybrid-2026-12-04`. The two pilot configs keep their
`2026-10-24` snapshots, and the full release's `2026-10-24` inventory TSV is
byte-identical to `gwas-catalog-ssf-eur-hybrid-2026-09-22.tsv`, the one
OGS-00011 was built from. A later acquisition, or a changed Selection, is a
re-freeze under a new snapshot id with `connectors` naming the new files.

### The rescue pass (issue #151)

The `rescue_upstream_harmonised` pass re-attempted every row the 2026-09-10
snapshot recorded as non-ready. Re-run it with:

```sh
# The non-ready set is derived from the previous snapshot, so the input is
# reproducible from tracked data rather than hand-listed:
awk -F'\t' 'NR>1 && $6!="ok" && $6!="already_present"{print $1}' \
  resources/inventories/gwas-catalog-ssf-eur-hybrid-2026-09-10.tsv > /tmp/not-ready.txt

pixi run python3 -m manifest_generation.providers.gwas_catalog.download_ebi_gwas_catalog_eur_hybrid \
  --accessions-file /tmp/not-ready.txt \
  --harmonised-index /data/opengwasdb/raw/ebi-gwas-catalog/harmonised_list-2026-09-22.txt \
  --manifest /data/opengwasdb/raw/ebi-gwas-catalog/eur-hybrid-rescue-upstream-harmonised-manifest.tsv
```

It is idempotent: files already in the mirror are not re-fetched, so a second
run reproduces the same manifest.

**Delta, 2026-09-10 -> 2026-09-22.** The candidate pool is unchanged at 6,035.
Ready rises 4,570 -> 4,783 (+213: 111 quantitative, 102 case-control, +122.6 GB
compressed). No Analysis lost readiness. Both snapshots stay in git so the
delta stays reviewable.

The rescue pass reclassified 213 rows to `already_present`:
- 33 accessions harmonised upstream since initial acquisition;
- 105 accessions publishing an `odds_ratio` effect column (read as `log(odds_ratio)`);
- 1 accession publishing `BETA` in uppercase (`GCST90044776`);
- 74 quantitative accessions publishing a signed `z_score` with per-row sample size and EAF.

The remaining non-ready rows are not transient failures:

| Status | n | Why |
| --- | --- | --- |
| `missing_remote_harmonised_yaml` | 1,104 | No harmonised GRCh38 file upstream. EBI's own `sumstats_harm_status` database records most as `cannot_harm`. |
| `header_rejected` | 98 | Downloaded, but no usable effect column: 95 have no effect column at all; 2 are case-control accessions reporting z-score only (`GCST007228`, `GCST90010719`), which cannot derive a log-OR; 1 is a quantitative z-score accession with no sample-size column (`GCST90134637`). |
| `data_absent_upstream` | 49 | A filename resolved, but upstream serves HTTP 404 for the association file — an orphan `-meta.yaml`, or a stale `harmonised_list.txt` entry. |
| `metadata_rejected` | 1 | Sidecar declares GRCh37. |

The earlier `data_failed` count was misleading: all 52 turned out to be
permanent absence, not a transfer that could be retried.

## Candidate generation (issue #153)

The shared pipeline turns the frozen Source Inventory into a
**candidate** Release Bundle (`stores/OGS-xxxxx/`, `status: candidate`). It runs
preflight, derives the canonical resolver manifest, invokes
`opengwasdb resolve-analyses`, accounts every resolver record, applies the
registry's membership/exclusion policy, and emits the bundle through the shared
emitter (`src/manifest_generation/emit.py`), which checks it against the
Release Bundle contract and replaces only an earlier candidate. It never
builds, validates or accepts a Store, and it never invokes Store Release Build.

```sh
# Freeze, preflight, resolve, verify, render and emit in one run; rerunning it
# reuses the frozen inventory and every matching Resolution Record:
pixi run generate-candidate OGS-00011 \
  --config resources/generators/gwas-catalog-eur-hybrid/release-eur-hybrid-full.yaml \
  --cores 64
```

**The resolver (#557, #643).** OGS-00011's 0.3.0 Resolution Records came from
opengwasdb 0.14.1 at commit `1230629a`, against the format-1 gnomAD list
`/data/opengwasdb/reference/gnomad-v4-common-hg38-v2/EUR-variants.txt.gz`. That
install (`/data/opengwasdb/work/refresh-491/stores`) is gone. The owner accepted
0.14.1 and 0.45.0 as agreeing on 27 Dec 2026, from 40 Analyses resolved again
under 0.45.0. `docs/data/reviewed-resolvers.json` records the review: both
builds, the evidence and what it does not cover. So the config's `resolver`
block now names only `variant-reference`: the pinned engine resolves, against
the list OGS-00011's settings name. The settings digest (formula 2,
`8d992272…`) is the one OGS-00011's receipt reads back to, and each Increment
records the review as `resolver.build_review`. Every route refuses an Increment
resolved by a build no review names together with 0.14.1. A later engine pin
needs a review naming it too, even where its `resolve_manifest.py` is unchanged
(0.45.1 and 0.46.0 hold 0.45.0's). `tests/release-config/test_resolver_settings_digests.py`
fails until one does.

The resolver owns the worker pool and the per-Analysis checkpoints, so
`--cores` is passed to `opengwasdb resolve-analyses`. Every run reuses each
successful record whose fingerprint still matches (source file, checksum and
size, tool revision, references, extraction panel, gates, method tier and
per-Analysis requests) and re-resolves the rest, so a rerun after an
interruption picks up where it stopped. There is no `--resume`; passing it is
refused, because reuse is automatic (#284).

Resolution Records are kept once per Source Collection, not per Store Release
(#284, ADR 0036): a Trial Store Release, this full release and any other
Selection of `gwas-catalog-ssf` share them, so an Analysis one of them resolved
is not resolved again. They live in the collection's Resolution Area under the
resolution root, a deployment setting: `--resolution-root`, else
`OPENGWASDB_RESOLUTION_ROOT`, else `ogstores.yaml`'s `resolution_root`
(`/data/opengwasdb/work/resolution`).

```text
<resolution-root>/gwas-catalog-ssf/
  .lock                     held by the resolving run and its resolver
  checkpoint/<settings-digest>/   resolve-analyses' records directory, one per
                            set of resolver settings
  records/<analysis>/<fingerprint-digest>/<record-sha256>.json   kept, write-once
<work-root>/OGS-xxxxx/resolver/
  analyses.tsv  resolve.log  index.json  resolution_receipt.json
```

Two runs over the collection cannot resolve at once: the second stops with
"Resolution Area ... is locked by another run or its resolver" and quotes the
holder. Re-run it when the first finishes. If the first run was killed, its
resolver keeps the lock until it exits too. `verify` and `emit` need no lock.

### Stages

Pass `--stage <name>` to run one stage against the records the Work Root's
receipt names (also how `workflow/generate.smk` wires the coarse DAG):

| Stage | What it proves / produces |
|---|---|
| `freeze` | Finds the frozen inventory the release config names and proves it was frozen for this Source Collection and Selection, or freezes it from `source_collection.connectors`. Writes `<work-root>/OGS-xxxxx/freeze/<snapshot>.json`. |
| `preflight` | The frozen inventory still matches the mirror, the declared Reference Resources exist, and every study design has a method tier. Writes `<work-root>/OGS-xxxxx/preflight/<snapshot>.json`. |
| `prepare` | The canonical resolver manifest from the frozen exact `data_file` paths, the per-design method tiers and the frozen Source Metadata Table. |
| `resolve` | Invokes `opengwasdb resolve-analyses` into the collection's Resolution Area, keeps the Selection's records there, and writes `index.json`, `resolve.log` and the `resolution_receipt.json` that names those records and binds the run to its contract. |
| `verify` | Reads exactly the records the receipt names and requires the current contract, every record checksum and every record digest to match it; refuses a missing, stale, edited, duplicate or incompatible-schema record, or one outside the Selection. |
| `render` | Maps every Analysis's Trait Ontology (#286) from the frozen Source Metadata Table and the config's Canonical Trait Mapping Table, applies release policy, checks the pinned schema, and writes the bundle into `<work-root>/OGS-xxxxx/bundle/`. |
| `emit` | Emits the rendered bundle into `stores/OGS-xxxxx/` through the shared emitter, which runs `bundle.check()`. |
| `all` | Default: every stage in order. |

Useful options: `--registry-root` (default `stores/`), `--work-root` (default
`output.work_root`) and `--resolution-root` (default `OPENGWASDB_RESOLUTION_ROOT`,
else `ogstores.yaml`). The Canonical Trait Mapping Table is the release config's
`trait_ontology_mapping` resource.

A standalone `--stage verify` or `--stage emit` requires the
`resolution_receipt.json` a successful `resolve` wrote. The receipt binds the
resolver manifest, the declared gates / ancestry reference and fine-group map /
extraction panel / reference-AF resources, the installed resolver's content
identity, and every Analysis's kept record: fingerprint digest and checksum.
Changing any of those (or a source file) after resolving makes the receipt
stale, and `verify`/`emit` fail and tell you to re-resolve rather than freezing
stale records into a candidate. `--cores` and the resolution root do not change
the contract or the bundle tables and sidecars. A receipt written
before #284 (`receipt_schema_version` 1, records under the Work Root's
`resolver/records/`) is refused as historical: re-run `resolve`.

### Candidate output and controlled exclusions

```text
stores/OGS-xxxxx/
  release.yaml    build.yaml    analyses.tsv    validation.yaml
  sidecars/ source_readiness.tsv ancestry.tsv sd_estimation.tsv exclusions.tsv reference_overlap.tsv
            quality_checks.tsv
```

* `sidecars/quality_checks.tsv` (#285) records, for every selected Analysis,
  each Quality Check's result and measurement, passing or not; the release's
  thresholds and any `quality_checks:` override are in `validation.yaml`. See
  [the schema](../../../docs/release-metadata-schema.md#quality-check-sidecar).

* `analyses.tsv` holds every selected ready Analysis. Non-member rows stay in it
  with `exclude_from_build: true` and a controlled reason in `inclusion_reason`.
* Membership is the frozen inventory's; the candidate metadata table
  (`resources/data/derived/store-candidates-analyses.tsv`) is joined only for
  resolved labels, publication identity, total N and the case/control counts the
  OpenGWASDB schema needs for `log_or` rows.
* Issue #152's policy is encoded here: full-reference AF ancestry assignment;
  source-AF-only quantitative estimation; case-control rows on
  `log_or`/`binary_trait`; and controlled exclusions (with the reason recorded in
  `sidecars/exclusions.tsv`) for non-target or unassigned ancestry, EAF
  orientation failures, unusable source AF, incomplete metadata, ordinary
  resolution failures, and a successful record whose own tally of build-eligible
  rows is zero (`no_build_eligible_rows`: no row has a finite effect and a
  positive standard error), Analyses on the reviewed placeholder-effect list
  (`effect_placeholder_rows`, see below), and -- when
  `store_composition.require_maf_filtered` is on -- otherwise admissible
  Analyses with no applied MAF floor (`not_maf_filtered`, see below).
* Duplicate-content accessions (`GCST90565871`/`GCST90565872` and
  `GCST90624704`/`GCST90624705`) are surfaced in `sidecars/source_readiness.tsv`
  and a warning; they are never silently collapsed.

### Reference-overlap gate (#174)

`sidecars/reference_overlap.tsv` and the `validation.yaml` `reference_overlap`
block measure how much of an included Analysis's source the declared variant
reference covers, and the gate projects off-reference overflow before a Hybrid
build commits to it. When a resolver record carries the post-INFO
`build_eligible_rows` diagnostics, the denominator is the Analysis's
build-eligible rows and the sidecar reports `build_eligible_rows`,
`build_eligible_rows_on_variant_reference`,
`build_eligible_rows_off_variant_reference` and `build_eligible_rate`. The gate
falls back to the legacy pre-INFO `rows_scanned` /
`variant_reference_rows_matched` columns only for a record that does not carry
the new diagnostics; the legacy columns are always kept so an older record is
still reviewable. The summary names the denominator it used in
`projected_off_reference_basis` (`build_eligible_rows`, `legacy_rows_read`, or
`mixed`). A carried-but-unusable count (an invalid or inconsistent on/off split,
or an absent count with no usable legacy fallback) is treated as a missing
measurement, never as a zero off-axis share. An *explicit integer zero* is not a
measurement at all: the membership policy excludes such an Analysis up front as
`no_build_eligible_rows` (#176), so it is never reported as a missing overlap and
never refuses the candidate.

### INFO threshold contract and core integration (#175)

`defaults.info_score_threshold` requests a finite floor in `[0,1]` (default
`0.6`); explicit `0` disables filtering. Candidate `analyses.tsv` emits a
numeric threshold only on per-Analysis resolver evidence; every other Analysis
emits literal `NaN` and empty declaration cells, even with an explicit zero
request. The frequency a MAF column carries is not an imputation score, and a
header that merely resembles `INFO` is not a declaration either: neither the
reader's `effect_allele_frequency` nor a look-alike name becomes INFO. An
Analysis with no resolver evidence is reported as unavailable, not as filtered
or quality-passing. Legacy bundles without the column remain valid.

An optional `release_policy.imputation_score_declarations` path may point to an
explicit, reviewed TSV (relative to the repository root or absolute). It must
have **exactly** these headers in order:

```text
analysis_id\timputation_score_column\timputation_score_kind\timputation_score_provenance
```

Each `analysis_id` must occur in the frozen inventory at most once. The column
name is the exact, case-sensitive source header (no normalization); the kind is
`imputation_info` or `imputation_r2`; provenance must cite independent provider
semantic evidence (e.g. a provider data dictionary), not a header guess or
MAF/EAF. Unknown IDs, duplicate IDs, malformed rows and unsupported kinds fail
prepare. `release-eur-hybrid-full.yaml` sets this path to the committed
`score-declarations.tsv` (derived below). An Analysis absent from the table
passes literal `NaN` and empty declaration columns to the resolver. A mapped
Analysis passes the requested numeric threshold (including `0`) and the exact
three fields to the resolver manifest. The manifest checksum, declaration file
checksum and score fields in the resolver's per-Analysis fingerprint bind
verify/emit to the reviewed input; a resolver that does not fingerprint a
mapped declaration fails verification. Changing the mapping requires re-resolve.
A source header that happens to resemble INFO/R2 or a MAF column is never
automatic evidence. Without this optional input, legacy configuration works.

**Emission rule.** For a mapped Analysis, finalisation emits the requested
numeric threshold plus the exact declaration triple only when **all** of these
hold:

1. the resolver record's `diagnostics.info_score_state` is `disabled` (explicit
   zero) or `filtered` (positive floor) -- the two post-INFO states core writes;
2. `diagnostics.info_rows_usable > 0`; and
3. the record's per-Analysis fingerprint still binds the exact
   `info_score_threshold` and declaration triple from the manifest.

Every other Analysis -- undeclared, a legacy record without the #175
diagnostics, or a mapped Analysis whose evidence is unusable -- emits literal
`NaN` and empty triple cells. A mapped Analysis with zero usable scores is
*included*: core no longer reports it as a controlled failure (#176), and the
record's `info_score_state = "no_usable_scores"` is read as no evidence, so the
Analysis stays in the bundle with literal `NaN` INFO cells. The capability-wide
`VALIDATED_INFO_SCORE_READERS` allowlist is retired: only the per-Analysis
record evidence decides, because a reader capability cannot prove an
individual source's declared score is valid, and the manifest declaration
alone is not evidence.

`analyses.tsv` therefore carries four optional INFO columns: the requested
`info_score_threshold` plus `imputation_score_column`,
`imputation_score_kind` and `imputation_score_provenance`. Manifest
Generation's rules (`src/manifest_generation/generation_rules.py`, #250)
reject a numeric threshold without the complete triple and a triple without a
numeric threshold.

### Deriving the score declarations (#176)

`release-eur-hybrid-full.yaml` sets `release_policy.imputation_score_declarations` to the committed
`score-declarations.tsv`, which `derive_score_declarations.py` derives
deterministically from the header of every ready inventory row:

```sh
# <snapshot_id> is the one release-eur-hybrid-full.yaml names
# (source_collection.inventory.snapshot_id), gwas-catalog-ssf-eur-hybrid-2026-12-04
# since #557:
pixi run python3 -m manifest_generation.providers.gwas_catalog.derive_score_declarations \
  --inventory resources/inventories/<snapshot_id>.tsv
```

The synonym table is fixed and case-sensitive (the OGS-00011 admission
contract, #176), first match in the listed order wins, and look-alikes
(`additional_info`, `lowQuality`, z-scores, `r2_iCOGS`,
`mmm_var_info_nonmissing`, ...) are never declared. A header with no synonym is
absent from the output; the candidate then emits literal `NaN` for it. Re-run
the command and commit the result when the frozen inventory changes, rather
than hand-editing the TSV.

### MAF threshold contract (#176)

`defaults.maf_threshold` requests a per-Analysis MAF floor in `[0, 0.5]`;
`0` disables filtering and omitting the key means no MAF filter at all. The
frozen Source Metadata Table's `genotyping_technology` column (the GWAS Catalog
adapter writes it from each `-meta.yaml`, #347) decides the per-Analysis
exemption: an Analysis is exempt (emitting literal `NaN`) only when that list is
non-empty and **every** technology appears in
`release_policy.maf_filter_exempt_genotyping_technologies`; missing technology metadata
is never an exemption. `release-eur-hybrid-full.yaml` sets `maf_threshold: 0.005` and
exempts `Whole genome sequencing` and `Exome-wide sequencing` (operator
decision, #176): the 158 sequencing-only Analyses carry no MAF floor because
their low-frequency calls are observed rather than imputed, while an Analysis
that also lists a genotyping array is filtered.

An optional `release_policy.maf_filter_exempt_analyses` path may point to a reviewed TSV
(relative to the repository root or absolute) that exempts individual Analyses
with a recorded reason. It must have **exactly** these headers in order:

```text
analysis_id\treason
```

Each `analysis_id` must be non-empty and occur at most once, and `reason` must
be non-empty; a missing file, a different header, a blank id and a duplicate id
all fail configuration with the file and line. `release-eur-hybrid-full.yaml` sets this path
to the committed `maf-filter-exemptions.tsv`, which exempts `GCST90428462` and
`GCST90428463`: every row of both carries `effect_allele_frequency = 0.0`, a
placeholder the study metadata's own `minor_allele_freq_lower_limit` (0.01) says
is not a real frequency, so core reads the frequency as missing and a MAF floor
would compare against a fabricated zero (operator decision, #176, 2026-09-29).
An exempt Analysis emits the same literal `NaN` as an exempt technology; the
resolution receipt contract records the exemption file and its
`analysis_id -> reason` mapping, so changing either makes the receipt stale and
requires a re-resolve.

An optional `release_policy.effect_placeholder_exclusions` path points to a reviewed
TSV of the same shape and validation (`analysis_id`, `reason`). Each listed
Analysis is excluded at emit as `effect_placeholder_rows` (category
`effect_scale`), with its `reason` as the exclusion detail. It exists for
sources that write an effect they did not estimate as
`±2.2250738585072014e-308` (the smallest normal double, so only the sign
survives) with `standard_error` 0. Core derives a missing standard error from
the effect and the p-value (opengwasdb#236) and refuses only an effect of exactly
0, so such a row would be stored as an effect of ~0 with a standard error of
~1e-308. `release-eur-hybrid-full.yaml` lists the 27 included OGS-00011 Analyses that carry
at least one such row in a full-file scan (2026-09-30). Four are almost entirely
placeholder (`GCST90454200/1`, whose SD then estimates as exactly 0, and
`GCST90565871/2`); the other 23 have fewer than 0.5% of rows affected. This is
an emit-time membership decision; it does not change the resolver manifest or
receipt. Remove the table once core refuses the placeholder itself.

Independently, a quantitative Analysis whose phenotype-SD estimate is not a
positive finite number is excluded as `sd_no_qualifying_evidence`: the builder
refuses a non-positive `original_sd`.

The resolver manifest carries the derived `maf_threshold` per Analysis.
Candidate `analyses.tsv` emits the numeric value only on resolver evidence: the
record's `diagnostics.maf_state` is `disabled` or `filtered` **and** the
per-Analysis fingerprint still binds the same `maf_threshold`. Every other
Analysis emits literal `NaN`. `verify` requires a numeric request to be bound
by the fingerprint, exactly as it does for the INFO threshold, and the
resolution receipt's contract records the configured default and both exemption
rules, so changing any of them makes the receipt stale. Manifest Generation's
rules reject any `maf_threshold` value that is not literal `NaN` or a finite
number in `[0, 0.5]`.

### Effect-consistency check (#413, opengwasdb#345)

From opengwasdb 0.4.0, `resolve-analyses` checks that an Analysis's effect
agrees with its own source's p-value (opengwasdb ADR 0069,
`docs/spec/resolver-effect-consistency.md` there). It catches a `beta` column
that holds odds ratios, or an `odds_ratio` column that holds log-odds, which
resolved without complaint before. It samples the rows the build would admit
that have a usable effect and SE, a source p in `(0, 1]`, and an SE *not*
derived from that p (opengwasdb ADR 0055). The sample is deterministic: the
`evidence_sample` rows (default 20,000) with the lowest `site_hash`. For each
row it compares the p implied by the stored z (`beta / se`) with the reported
p, as `Δ = log10 p_implied − log10 p_source`, and takes two medians: the median
|Δ| and the median signed Δ. From opengwasdb #370 (ADR 0069's 18 Nov 2026
addendum) the check refuses on either: a stored z that carries no signal gives
Δ ≈ −log10 p_source, whose null median is log10 2 = 0.30, so the |Δ| rule cannot
refuse it, while every clean source's signed median is near 0.

The measurement is recorded beside the other diagnostics, as
`diagnostics.effect_consistency`:

| field | meaning |
|---|---|
| `n_rows_considered` | comparable rows the scan saw, before the sample bound |
| `n_rows_compared` | rows in the bounded sample the medians are over; `0` for a skip |
| `sampled` | whether the bound left comparable rows out |
| `median_abs_delta` | the refusal statistic, median \|Δ\|; `null` for a skip |
| `median_delta` | median signed Δ; negative means the implied p is smaller than the reported one, so the stored z is too large; `null` for a skip |
| `skip_reason` | `null` when compared; otherwise why nothing was compared (below) |
| `refused` | whether either statistic exceeded its threshold |
| `refused_by` | `"median_abs_delta"` or `"median_delta"` when refused, else `null` |

A record whose scan did not complete has `diagnostics.effect_consistency:
null`. That is no measurement, which is not the same as a skip: a skip is a
fact about a source that was read. The threshold and the minimum row count the
verdict was drawn under are fingerprinted, as
`fingerprints.resolution_config.effect_consistency: {max_median_abs_delta: 1.0,
max_median_delta: 0.1, min_compared_rows: 50}`. `max_median_delta` is the
fingerprint field #370 added. The resolver has no CLI flag for any of the three,
so this pipeline always runs the defaults.

- **A refusal.** When either rule fires, the record has
  `status: controlled_failure`, `refused: true` and `refused_by` naming the
  rule. The |Δ| rule is tested first: `median_abs_delta` above 1.0 (one order of
  magnitude). The second, from #370, is `median_delta` above `max_median_delta`
  (0.1): only the positive side is refused, because the negative tail reaches
  −0.34 among clean sources. The `error` names the rule, the statistic that
  fired and its value, the other median, the row count and the threshold.
  `render` excludes the Analysis as `resolution_failed`, with that error as the
  detail, as it excludes any controlled failure. A `controlled_failure` record
  is always re-run, never reused. The source stays out until it is repaired
  or its Column Map remapped.
- **`skip_reason`.** A skip refuses nothing. The Analysis goes on with no
  effect-consistency evidence:
  - `no_source_p_value`: no admitted row has a usable p, because there is no
    p column, no value in `(0, 1]`, or the reader carries none (GWAS-VCF and
    BESD, for now);
  - `all_se_from_p_value`: every row's SE was derived from its p, so the
    comparison would be circular;
  - `too_few_rows`: fewer than 50 rows were compared.
- **Records resolved before the check, or before #370's threshold,** keep
  `record_schema_version` 1, but their fingerprint digest differs. The next resolve of every Source Collection
  recomputes them under `--resume` rather than reusing them, and the Resolution
  Area keeps the new records beside the old.

On OGS-00011's 4,783 sources the check refuses 4 (0.1%):
- `GCST002047` (median |Δ| 1,732) and `GCST004461` (247), the two cases #403
  named;
- `GCST90503316` (813) and `GCST90165257` (12.9), which the check found (#412).

The largest clean source is 0.346. A regenerated OGS-00011 candidate therefore
excludes those four as `resolution_failed`, unless they are repaired or
remapped first.

**The signed rule (#370).** `max_median_delta` 0.1 refuses 11 more of the
3,767 compared sources (calibrated with the real `resolve-analyses`, each scan
stopping at 1M rows; whole-file confirmation in the engine's ADR 0069
addendum). The clean maximum is +0.0148, so 0.1 is 6.8× above it, and the
smallest flagged is +0.2522 (whole-file), 2.5× above. Ten are data-broken
sources (+0.2750 … +0.3413); the eleventh is `GCST90446466`, whose `p_value`
column holds 1 − p/2 while its beta and se are sound (owner decision,
2 Nov 2026, opengwasdb#370). Nothing the #345 check passed and the data
supports is refused: every clean source stays.

### Store composition (#203)

`release_policy.store_composition.require_maf_filtered` is an optional release-config
rule deciding whether a shared Store may admit an Analysis with no applied MAF
floor. Absent or `false`, membership is unchanged; `true` requires a positive
`defaults.maf_threshold` and adds one gate after every other membership decision:
an otherwise admissible Analysis whose emitted `maf_threshold` is literal `NaN`
is excluded as `not_maf_filtered` (category `store_composition`), and its
exclusion detail records the requested floor, the resolver's `maf_state`, the
source's `genotyping_technology`, and how many of its build-eligible rows are off
the variant reference. An Analysis excluded for any other reason keeps that
reason.

The rule exists because the 148 included Analyses the sequencing exemption
leaves unfiltered in `release-eur-hybrid-full.yaml` (97 WGS and 51 WES) carry 49,537,183
Overflow variants -- 32.9 % of `OGS-00011`'s Overflow -- on 63,770,673 rows, and
49.3 M of the axis's 75.9 M variants below 0.5 % MAF are carried only by them.
Build and validation scale with that axis (opengwasdb #254), even though the
Store opens in about 0.29 GiB (opengwasdb #252). Issue #203 called these Analyses
"no-EAF", but they report EAF: every one passed the EAF-orientation check, 126
had their phenotype SD estimated from source MAF, and a sampled WGS source
(`GCST90446475`) carries `effect_allele_frequency` on every one of its first 2 M
rows, 81 % of them below 0.5 % MAF. They are exempt from the floor, not
unfilterable, so the rule is worded as "rows were MAF-filtered" rather than "the
source reports EAF". See
[ADR 0033](../../../docs/adr/0033-shared-stores-admit-only-maf-filtered-analyses.md).

The gate is an emit-time membership decision, like `effect_placeholder_rows`: it
does not change the resolver manifest or the resolution receipt, so toggling it
needs only `--stage emit` and never a re-resolve. Every candidate
`validation.yaml` gains a top-level `store_composition` block recording whether
the rule ran, the configured floor, how many included Analyses have no applied
floor and how many were routed, and the off-reference row sums for each (a sum
is `null` when no `variant-reference` is declared or any counted Analysis lacks
the resolver count). Two warnings become `Review:` lines: one when Analyses were
routed as `not_maf_filtered`, and -- when the rule is off but a floor is
configured -- one when included Analyses have no applied floor, so a later
release cannot silently re-inflate the axis. With the rule on, `release.yaml` notes state the composition the Store
admits.

The 148 routed Analyses need their own sequencing Store, a separate Store
Release not yet made (follow-up work).

### Human review before acceptance

A successful run leaves `status: candidate`. Nothing in this workflow accepts,
registers or builds it. A human reviewer should:

1. read `release.yaml` (the frozen inventory checksum, the executed resolver
   argv, the inclusion/exclusion counts) and `validation.yaml`;
2. review every row of `sidecars/exclusions.tsv` and decide whether each reason
   is acceptable for this release (a non-`EUR` assignment or an orientation
   failure is expected evidence, not necessarily a defect);
3. resolve the duplicate-content groups in `sidecars/source_readiness.tsv`;
4. inspect the dense-axis / `--variant-reference` choice for the Hybrid Recipe,
   which `release-eur-hybrid-full.yaml` deliberately leaves undeclared (see below);
5. only then accept the bundle, set `accepted_at`, and let Phase A build it.

A generated candidate is a reviewed git change like any other: commit
`stores/OGS-xxxxx/`, regenerate the master list (`pixi run index`) so
`stores.tsv`/`STORES.md` include it, and open a pull request. The emitter has
already written the bundle's generated `summary.yaml`; `index` rewrites it
identically, so `bundle-check` and the CI clean-tree gate stay green.

`release-eur-hybrid-full.yaml`'s `build` block declares the reader capability and assembly
but no `variant-reference`/`reference-panel`: the full release's Dense-Component
axis is a Reference Resource decision for acceptance, and inventing a host path
would bind the candidate to one machine. The candidate is schema-valid and
plannable without it; acceptance may add one before the Store is built.

## Settled Decisions (issue #152)

Both Reference Resource decisions required before Phase B candidate generation (issue #153)
are finalized and ratified on empirical concordance evidence:

1. **Ancestry Extraction Method:** Retain Method A (full reference scan `ref_freqs.hg38.tsv.gz`,
   `extraction_panel: null`). `qc-panel-hg38` was evaluated on the preregistered 106-Analysis sample
   and rejected due to failing the genome-wide concordance gate (95.1% < 98.0% threshold) caused
   by overlap drop on non-standard arrays. Full evidence is in `docs/qc-panel-concordance-report.md`.
2. **Reference-AF Fallback Policy:** Adopt Option 3 (**Source-AF-Only**). `release-eur-hybrid-full.yaml` sets
   `effect_scale_validation.reference_resources: []`. Quantitative Analyses lacking usable source AF
   receive an explicit `skipped` resolution (`no_reference_resource_for_ancestry`) and are excluded from
   candidate release membership rather than estimated against an absent panel.

The earlier ten-Analysis pilots live in this directory as
`config-pilot-10.yaml` (case-control) and `config-quant-pilot-10.yaml`
(quantitative), and their Release Bundles are `stores/OGS-00004` and
`stores/OGS-00005`.

## QC Panel Concordance Study (issue #152)

The study was preregistered at `docs/spec/qc-panel-concordance-preregistration.md`
and the ratified final decision report is at `docs/qc-panel-concordance-report.md`.

```sh
# 1. Generate / re-generate the frozen stratified sample manifest (106 Analyses):
pixi run concordance-sample

# 2. Run the concordance study in a Herdr pane using up to 64 cores:
pixi run --environment dev concordance-run --cores 64 \
  --out-dir /data/opengwasdb/work/gwas-catalog-eur-hybrid/concordance

# 3. Review the generated comparison artifacts:
#    - /data/opengwasdb/work/gwas-catalog-eur-hybrid/concordance/concordance_results.json
#    - /data/opengwasdb/work/gwas-catalog-eur-hybrid/concordance/concordance_comparison.tsv
#    - /data/opengwasdb/work/gwas-catalog-eur-hybrid/concordance/concordance_report.md
```

### Reference-AF Fallback Policy

This release adopts an explicit **Source-AF-Only** policy:
- `release-eur-hybrid-full.yaml` sets `effect_scale_validation.reference_resources: []`.
- Quantitative Analyses lacking usable source AF receive an explicit `skipped`
  resolution with reason `no_reference_resource_for_ancestry` and are excluded
  from the candidate manifest.
- The absent panel `/data/opengwasdb/reference/ukb-hg38` is never treated as usable evidence.

## Dense per-ancestry acquisition (PMID 39024449)

The same harmonised-file downloader also acquires the four single-publication
dense stores split out of PMID 39024449 (Verma et al. 2024, VA Million Veteran
Program), planned as OGS-00012..OGS-00015. The candidate table already
partitions that publication into per-ancestry `dense__pmid-39024449__*` store
keys, so acquisition is one pass per key against this same mirror:

```sh
src/manifest_generation/providers/gwas_catalog/download-ebi-gwas-catalog-dense-pmid39024449.sh
```

The wrapper loops the four keys (`European`, `African`,
`Hispanic-or-Latin-American`, `East-Asian`), writes
`dense-pmid39024449-<ancestry>-download-manifest.tsv` beside the eur-hybrid
manifests, and re-runs each key so a 404 caused by EBI load is re-attempted
rather than frozen as absent.

**Raw fallback.** Many of this study's accessions are in EBI's
`harmonised_list.txt` but publish only the raw `<GCST>.tsv.gz` (GRCh38
GWAS-SSF v1.0, `is_harmonised: false`) -- the harmonised `<GCST>.h.tsv.gz`
directory genuinely does not exist. For those the harmonised pass records
`missing_remote_harmonised_yaml`/`data_absent_upstream`, and a second pass
(`src/manifest_generation/providers/gwas_catalog/download_ebi_gwas_catalog_raw.py`) then downloads the raw
pair into the same mirror layout, writing
`dense-pmid39024449-<ancestry>-raw-download-manifest.tsv`. It skips every row
the harmonised pass already obtained, so nothing is fetched twice, and it
records the raw `genome_assembly`/`file_type`/`is_harmonised` fields so a later
harmonisation-migration step has the provenance it needs. The raw pass is
acquisition only: which pass supplies membership is still a Phase B decision.

## Pieces

- `resources/inventories/` — the frozen snapshot, sample manifest, and what their columns mean;
- `src/manifest_generation/source_inventory.py` — the freeze merge rule, the
  readiness vocabulary, and preflight;
- `src/manifest_generation/concordance_sampling.py` — deterministic stratified sampling;
- `src/manifest_generation/qc_panel_concordance.py` — concordance comparison engine & metrics;
- `docs/spec/qc-panel-concordance-preregistration.md` — locked preregistration document;
- `docs/qc-panel-concordance-report.md` — finalized decision & empirical concordance evidence report;
- `src/manifest_generation/providers/gwas_catalog/download_ebi_gwas_catalog_eur_hybrid.py` — acquisition,
  which writes the status manifests the freeze merges;
- `src/manifest_generation/providers/gwas_catalog/download_ebi_gwas_catalog_raw.py` — raw-file fallback for
  accessions EBI did not harmonise, writing a separate status manifest.

## Screening declared effect scales

The scale of each Analysis comes from its sample description, which can be wrong (#643). Before
resolution, test it against the source:

```sh
pixi run effect-scale-screen analyses.tsv --out effect-scale.tsv --decisions decisions.tsv --jobs 24
```

`analyses.tsv` has `analysis_id`, `source_file`, `trait`, `stored_effect_scale`, `sample_size`,
`n_cases`, `n_controls` and optionally `trait_uri` and `p_value_test`. Leave `hold` and `untested` Analyses off the
roster until a reviewer has read the paper and added a row to `decisions.tsv` (`analysis_id`,
`scale`, `source`, `reason`). `convert` gives the factor for beta and SE; it does not rewrite the file.
Each row's `checksum` is the sha256 of the bytes the screen read. Named as the release's
`release_policy.effect_scale_screen`, the output is what generation reads before it resolves a new
Analysis: a `pass` for that checksum and declared scale, or a reviewed decision, or the Store's
published row for the same file and scale, and nothing else (docs/spec/release-config.md). The full
config names no screen yet, so a new Analysis there needs an `effect-scale-decisions.tsv` row until
the splice's files are screened.
Two holds are not about the scale's name: an SE that ignores allele frequency (`per_genotype_sd`,
whose factor differs by variant), and an SE rounded so coarsely that its z is better taken from the
P-value.

The same file read also compares whole-file hits by `abs(beta/SE)` with hits by P. A variant disagrees
far when one measure passes 5e-8 and the other fails 5e-7. At least five on one side, making more
than 5% of that side's hits, holds the Analysis. `hits_beta_se`, `hits_p`, `hits_both`,
`hits_disagree_beta_se` and `hits_disagree_p` report the two sides separately. Rare variants (MAF
below 0.005), unusable statistics and SEs derived from P are not compared. No comparable rows gives
`hits_status: untested`; an Analysis whose `p_value_test` is `joint_2df` gives `skipped`.
`scale_status` and `hits_status` keep both findings visible: a hits hold does not erase a scale
conversion or hold, and a reviewed scale decision does not settle a hits hold. `measured_status` keeps
the scale verdict the file gave, which `--decisions` never rewrites; generation reads only that, and
admits a held Analysis only on a row of the release's current `effect-scale-decisions.tsv`.

## Checking a panel-filled file's effect direction

A file whose frequencies `panel-frequency` filled from the LD panel cannot have its effect
direction tested by frequency, so the engine marks it `unverified` (ADR 0046 §8). Generation admits
it only on a `direction-checks.tsv` row for the file it resolves, by sha256: `passed`, or
`related_only` (it agrees with a related trait, not the same one) or `none_exists`, both admitted
`unverified`. A `related_only` row with a negative correlation needs `negative_expected` set to `yes`
and a reason saying why the inverse relation is expected. `failed` excludes it as `orientation_failure`, and no row as
`orientation_unreviewed`. A repaired copy has other bytes, so it needs a row of its own.

The table covers the splice's 573 GWAS Catalog candidates on panel frequencies (27 December 2026,
`/data/opengwasdb/work/legacy-migration/`), plus two left out, GCST90267357 and GCST90565360. Each
was compared at the HapMap3 variants, on the file it is resolved from:

- `passed` (195): z-scores correlate at 0.05 or more with a study of the same trait in OGS-00011, or
  agree in sign with FinnGen R13's, or agree in sign at the variants with |z| above 4.5 in both. The
  last is for traits with few loci, such as proteins; it needs three variants and 90% agreement, or
  75% over five loci.
- `related_only` (132): no such study, but a correlation of 0.05 or more with a related trait, in the
  direction the reason gives.
- `none_exists` (246): nothing suitable to compare with. The reason gives two tests that need no other
  study: whether linked variants agree in sign, and the share of minor alleles with a positive effect.
- `failed`: only the two left out. GCST90044700, GCST90014054 and GCST90096893 looked reversed; the
  owner had their effects reversed on 28 December 2026, and their rows are for the repaired copies.

The comparison studies often share a cohort with the candidate (UK Biobank, mostly). That is enough
to show direction, which is what the table records, and not independent replication.

## MAGIC keeps its own beta and SE

The owner withdrew the SE-from-P repair of MAGIC's GCST90002227, 232, 238 and 244 on 27 December
2026 (#643): the source takes beta and SE from the raw trait and P from a separate inverse-normal
analysis, and the study's own beta and SE are kept, from the original file, with an observed MAF
floor of 1%, its frequencies being 1000 Genomes'.

- **GCST90002232 and 244 are rebuilt.** `effect-scale-review/published.tsv` records
  `rebuild:original`, so `effect-scale-decisions.tsv` decides `sd` with no repair, and
  `maf-threshold-overrides.tsv` raises their floor from 0.5% to 1%. The splice's `--replacements`
  table declares each with `maf_threshold` 0.01 and its reason (`moved_filters`).
- **GCST90002227 and 238 stay as published** (`keep:published`). The live Store already holds the
  study's own beta and SE at their reviewed 4% and 2.5% floors (opengwasdb#371), stricter than 1%,
  so there is nothing to replace. Their published records carry no Top Hits counts, so they need
  no hits decision.

The scale decisions were 306 after this change; `derive_effect_scale_decisions --totals` prints
today's. False hits (past 5e-8 by beta/SE, P above 5e-7) at
the live floors are 4, 297, 108 and 85 for 227, 232, 238 and 244, 494 in all; after this change
they are 4, 206, 108 and 28, 346 in all (`tmp/O1/magic2.py`). At 1%, neither 232 nor 244 reaches
the engine's 5% hits rule. OGS-00032's GCST90002237 and 243 are unchanged.

**The four repaired copies in `/data/opengwasdb/raw/gwas-ssf/repaired/` (`GCST90002227.h.tsv.gz` and
the others, with their `.repair.json`) stay on disk, unused.** An Acquisition Manifest must not name
them: a repair no decision names is refused.

## Repairing a reviewed source fault

The reviewed source repairs run before resolution, ADR 0046 §9's seven, three for effects given for the wrong allele and one for betas in the odds ratio column:

```sh
pixi run repair-source reviewed-repairs.tsv --out-dir <new directory> --jobs 16
```

The reviewed table has exactly `analysis_id`, `source_file`, `repair`, `n_cases`, `n_controls`,
`source` and `reason`. One Analysis occurs once, so repairs cannot be combined. `repair` is
`se_from_p` for a rounded SE, `se_from_p_single_cohort` for the same on rows METAL marks with
`HetPVal` 1, `per_genotype_sd` for an effect per SD of genotype, `per_genotype_sd_standardised`
for one on a standardised phenotype too, `per_genotype_sd_lmor` for one a per-allele log-odds
conversion has already scaled, `linear_0_1` for the case-fraction conversion,
`neff_z_to_log_or` for an effect written as `z/sqrt(2pq Neff)`, `reverse_effects` where every
effect is for the other allele, `reverse_common_allele` where effects are for the minor allele,
`reverse_swapped_z` for a z-score that kept its sign where harmonisation swapped the alleles,
`beta_in_odds_ratio` for betas filed in the `odds_ratio` column, which harmonisation inverted where it
swapped the alleles, or `blank_chromosome_x` for effects that are wrong on chromosome X alone.
The command keeps the original and writes `<analysis_id>.h.tsv.gz` plus
`<analysis_id>.repair.json`; the JSON records the fault, review, tool version, both checksums
and row counts. An Acquisition Manifest for the corrected file carries `fault`, `repair`, its own
`sha256` and the source's `original_sha256`. The manifest writer uses a repair only when it was
made from the download it keeps, or from that download's panel-frequency fill.

Each cell is read as the engine's GWAS-SSF reader reads it: padding is trimmed, and `""`, `.`,
`NA`, `NaN`, `nan` and `None` are missing. A source the tool cannot read that way (a quote, a
carriage return inside a line, a control byte in a number, a short row) is refused. Only the cells
a repair changes are rewritten; every other byte is the source's. `--jobs` is the number of
processes: each source is read once and cut into bands of lines that they repair in parallel.

Running a review again into the same directory reuses the copy without repairing again. It first
checks that the record names the same review, the same case and control counts, the same values
derived from them, the same tool version and source checksum, and that the copy still has its
recorded checksum. Any other copy is not reused: the command fails and names what differs. An
interrupt (Ctrl-C) cancels the files not yet started, stops the running ones and publishes neither;
the command exits 130.

No repair takes away a precision the engine could use. For `se_from_p`, the SE and both interval
bounds are blanked only where the engine's own rule then derives a positive, finite SE from beta
and P. They are kept where P is zero, or so small that halving it gives zero, where beta is zero, or
where P or the effect is unusable; no row is dropped, and the record counts each outcome. For
`per_genotype_sd`, a row without a usable frequency has its effect (beta and any odds ratio) and
precision blanked rather than left on the old scale. The scale-changing repairs keep a row the
engine cannot use already (no effect, or no SE, interval or P-derived SE) as it is and count it,
refuse a file where scaling would leave a usable row without a precision, refuse an effect held as
an odds ratio, scale an interval only when it encloses beta, and blank and count any other. `linear_0_1` and `neff_z_to_log_or` require positive
case and control counts; `neff_z_to_log_or` refuses a file whose SE-implied Neff, over variants
with frequency 0.05 to 0.95, is more than 15% from the reviewed counts'.
`per_genotype_sd_standardised` multiplies by `1/(sqrt(2p(1-p)) sqrt(k(1-k)))` and
`per_genotype_sd_lmor` by `sqrt(k(1-k))/sqrt(2p(1-p))`. Both need the counts and record the case
fraction, and both refuse a file whose median SE times `sqrt(N)` is more than 5% from 1 or from
`1/(k(1-k))` respectively. Every repair that reads counts records its case fraction.
