# Release config

The one connector file written per Store Release (#287).

Governed by [ADR 0036](../adr/0036-manifest-generation-is-one-pipeline-fed-by-source-connectors.md):
a source plugs into Manifest Generation through four files. Three belong to the
Source Collection -- the Acquisition Manifest, the Source Metadata Table and the
Column Map ([source connectors](source-connectors.md)) -- and the fourth, the
release config, belongs to one Store Release. It names everything the shared
pipeline needs that is not the Source Collection's: the release's identity, the
Selection, the Build Recipe shape, the release policy and its Quality Check
overrides, the Reference Resources, and the collection-wide defaults.

| Contract | Owner |
|---|---|
| Schema and loader | `src/manifest_generation/release_config.py` (`load_release_config`) |
| Selection grammar | `src/manifest_generation/selection.py` ([spec](source-connectors.md#selection)) |
| Quality Check names and thresholds | `src/manifest_generation/quality_checks.py` |
| Indexed Variant Subset default | `src/manifest_generation/indexed_subsets.py` |

Loading is a gate. An unknown key at any level, a missing required field, a
value outside its vocabulary, a Reference Resource reference that names no
declared resource (or one of the wrong kind), and the legacy Selection grammar
are refused, each by name. Nothing is ignored and no required fact is
defaulted. A relative path is relative to the repository root.

A config states `release_config_version: 1`. A file without it predates this
schema: the generator configs that produced the committed bundles
(`config-full.yaml`, `config-pilot-10.yaml`, ...) are kept as the history their
bundles' `generator.commands` cite, and are refused here by that key. Epic #232
repointed the two pilots' Dense axis at the regenerated gnomAD directory and
left every other key of theirs unchanged.

## Keys

| Key | Required | Description |
|---|---:|---|
| `release_config_version` | Yes | `1`. |
| `label` | Yes | Source-natural release name, written to `release.yaml`. Never an identifier. |
| `association_coverage` | Yes | What associations the Store holds, written to `release.yaml` right after `label:`, in one vocabulary with opengwasdb (issue #341, [ADR 0040](../adr/0040-association-coverage-is-declared-in-the-release-bundle.md)): `gwas`, `cis`, `cis_and_signals` or `signals_only`. It is declared, never inferred from the Store Layout. A region-filtered config must declare the coverage its `region_policy.association_coverage` names, so the two cannot disagree. |
| `access_posture` | No | `public`, `controlled` or `embargoed`; `public` only when the key is absent, so an explicit `false` or blank is refused. |
| `trial` | No | `true` for a Trial Store Release: a deliberately small release that exercises a Source Collection, Source Format or Store Layout (#321). It must be a YAML boolean, so a quoted `"yes"`, a number or `null` is refused. `true` writes `trial: true` to `release.yaml` ([the schema](../release-metadata-schema.md#releaseyaml)). Absent or `false` writes no key, which means `false`, so such a release renders exactly as before the key existed. Every shipped pilot and probe config sets it. |
| `description` | Yes | Prose for `release.yaml`. |
| `notes` | No | Prose; the candidate's own evidence notes follow it in `release.yaml`. |
| `source_collection` | Yes | The Source Collection and its files (below). |
| `shared_hybrid` | No | `true` declares a Shared Hybrid (ADR 0046 §1): a Hybrid of unrelated studies in one ancestry, whose Increments may take Analyses from several Source Collections, each through its own release config that also declares it (`generate-candidate --increment --collection-config`). A YAML boolean, and refused unless `build.layout` is `hybrid` and `release_policy.selection_superpopulation` is one superpopulation: a Shared Hybrid has one ancestry, so a `multi-ancestry` one is refused by name. Absent or `false` keeps the one-source rule. The emitted `release.yaml` records it as `shared_hybrid: {ancestry: <superpopulation>}`, and that record, not the config, is what `bundle-check` and an Increment are held to. It changes no resolver setting, so declaring it leaves the bundle's settings digest as it was; its receipt contract gains `shared_policy_digest`, `collection_policy` and `redistribution`. |
| `selection` | Yes | The Selection, in #283's grammar: exactly one of `all: true`, `analyses: [...]` or `where: {...}`, with an optional `expect_rows` membership bound. |
| `build` | Yes | The Build Recipe shape `build.yaml` carries (below). |
| `completion` | No | For a reference-completed release, the recipe and the LD panel it completes against (below, #340, ADR 0037). |
| `indexed_subsets`, `indexed_subsets_opt_out` | No | Dense and Hybrid releases declare the maintained `hm3` Indexed Variant Subset by default; `[]` with a reason opts out; a Ragged release declares none (stores #210). |
| `defaults` | Yes | Collection-wide Analytical Metadata defaults and the method tiers (below). |
| `release_policy` | Yes | Membership policy inputs (below). |
| `quality_checks` | No | Quality Check threshold overrides: a registered check's name to its threshold for this release (#285). |
| `reference_resources` | Yes | The Reference Resources the run uses (below). |
| `ancestry_assignment` | Yes | What Analysis Resolution measures ancestry against (below). |
| `effect_scale_validation` | No | Phenotype-SD evidence settings (below). |
| `trait_ontology_mapping` | Yes | The Canonical Trait Mapping Table (below). |
| `column_map` | No; required exactly when `build.options.source-reader-capability` is `opengwasdb.column-map` | The Column Map the release reads its sources through: `builtin: <name>` or `path: <file>`, one of the two (below, #292). |
| `region_policy` | No | For a region-filtered release, the regions acquisition filters its files to (below, #300). |
| `resolver` | No | For a release that keeps an earlier resolution, the resolver its Resolution Records come from: `executable`, `commit` and an optional `variant-reference` (below, #557). |
| `runtime` | No | `cores` (default 1, capped at 64 by preflight) and `min_free_gb` (default 0). |
| `output` | Yes | `work_root`: the root of the Store Release's Work Root, absolute or repository-relative like every path here. The resolution root is deployment configuration and `output.resolution_root` is refused (#284). |

### `source_collection`

| Key | Required | Description |
|---|---:|---|
| `source_collection_id` | Yes | One path segment; names the Resolution Area. |
| `connectors.source_metadata_table`, `connectors.acquisition_manifest` | No; both or neither | The connector files freeze reads. Absent when the config names only an already frozen inventory. |
| `inventory.snapshot_id` | Yes | The frozen Source Inventory's snapshot id. |
| `inventory.directory` | Yes | Where it is: `<directory>/<snapshot_id>.tsv`, `.meta.yaml` and the two frozen connector files ([freeze](source-connectors.md#freeze)). |
| `licences` | No | The collection's Licence Table (`resources/annotations/licences/<source_collection_id>.tsv`, `ogstores.licences`, #647), absolute or repository-relative. When named, every row's `license` is its study's licence from the table, keyed by the source's id, in place of `defaults.license` and the Source Metadata Table's cell, and a study the run takes with no row refuses it before anything is resolved: every ready study of a full generation, and only the roster's (each collection's share of it) for an Increment. No other column changes, and the table is not in the resolver's settings or the receipt's contract: a licence changes no resolution. |
| `redistribution` | No; required of every collection a Shared Hybrid's Increment takes rows from | The collection's redistribution terms (ADR 0046 §6): `terms` (what they are, or the written permission that is the evidence), `url`, `read_on` (the date they were read, `YYYY-MM-DD`) and `status`, one of `permitted`, `refused` or `unknown`. Only `permitted` enters a public Store: generation refuses any other status, and a `read_on` still to come, when the destination bundle's `release.yaml` `access_posture` is public, whatever the config says, and having been in legacy OpenGWAS is not evidence. |

**A Shared Hybrid's sources share one policy** (ADR 0046 §2). Each
`--collection-config` must equal the bundle's own config in every setting
`candidate_workflow.shared_policy` names: each resolver flag but `--column-map`
(with the checksum of each file it names), the resolver's identity,
`access_posture`, `association_coverage`, `build`, `indexed_subsets`,
`completion`, `region_policy`, `release_policy.selection_superpopulation`,
`store_composition.require_maf_filtered`, `trust_source_ancestry_without_af`,
`keep_unassigned_ancestry_as_warning`, `maf_filter_exempt_genotyping_technologies`,
`defaults.maf_threshold` and `info_score_threshold`, `quality_checks`,
`effect_scale_validation` and its resources, and the Canonical Trait Mapping
Table. A difference is refused, naming each setting. What it may declare for
itself, and is recorded by `collection_policy_digest`: its `source_collection`,
`selection`, `column_map`, text `defaults` and method tiers, and its reviewed
per-Analysis tables (`imputation_score_declarations`, `maf_filter_exempt_analyses`,
`effect_placeholder_exclusions`, `p_value_tests`, `sample_size_column_exclusions`,
`maf_threshold_overrides`, `case_count_overrides`, `not_imputed`,
`effect_scale_decisions`, `hits_decisions`, `reviewed_exclusions`, `direction_checks`,
`effect_scale_screen`, `ancestry_admissions`). `ancestry_admissions` is recorded
only where a release names it, so a collection that names none keeps the digest its
receipts carry. Its `label`, `description`, `notes`
and `output` are not read by an Increment.

A render is bound to the reviewed decisions its rows were rendered under: each
Resolution Receipt's contract records every row's `reviewed_exclusions`,
`effect_scale_decisions` (scale, repair and counts), `hits_decisions` and `direction_checks` entry.
Each row's recorded entries are compared with the ones the release config now
gives (`manifest_generation.render_decisions`) before `emit --from` stages a saved
render (a one-source candidate's or an Increment's), while `bundle-check` meets a
candidate or accepted Store Release or an open Increment, and before
`pixi run publish-increment` publishes an accepted Increment or `pixi run release`
builds a candidate or accepted release, fresh, dry, forced or on a staged retry
(`manifest_generation.render_gate`). With no resolution root on the host, as in CI,
`bundle-check` reports these checks `UNCHECKED` and passes; the others run them. The config is the resolved path the receipt records as `resolver.config`
(relative to the checkout when inside it), so a path holding a space is found again;
a receipt from before that names the `--config` and `--collection-config` of its
`invocation`. A difference, or a config that cannot be loaded, refuses the render
and asks for a fresh one. So does a receipt whose contract does not list every
decision table in `reviewed_decision_tables`: it was made before they were all
recorded, and nothing shows its rows current. A built release, a published
Increment and a publication whose Store is already swapped are history and are not
compared.

The pipeline's `freeze` stage writes the inventory from the connectors when it
does not exist, and otherwise checks that the existing one was frozen for this
Source Collection and this Selection. A frozen inventory is never overwritten:
a re-freeze is a new snapshot id.

### `build`

`layout`, `completion_state`, `command` and `post` are required, `options` is
not. `completion_state` is `observed_only` or `reference_completed`; a
`reference_completed` config declares the `completion` block that says what it
completes against, and an `observed_only` one declares none (below). `command` names an `opengwasdb` subcommand and `options` are its flags,
passed through verbatim: option semantics remain opaque here. Store Release
Build's bounded worker-count interpretation is recorded in ADR 0023's
stores#358 amendment. `post` accepts the boolean switches `top_hits`,
`overview`, `rho`, `clumps` and `validate`. A Dense build writes the Top-Hit
Index inline (stores#357). The plan requires `post.ld_stores` when Clumps is
enabled. Each mapping entry names an Assigned Ancestry and the path to its LD
Store (#526). Optional `post.ld_stores_y` and `post.ld_stores_mt` entries
require an ordinary `post.ld_stores` entry for the same ancestry (#572).
Manifest Generation validates the mappings with the Release Bundle checker
and carries the paths into `build.yaml`. An unknown key, a non-boolean
switch or a malformed mapping is refused. An
`indexed_subsets` entry takes only the Release Bundle contract's keys
(`name`, `resource_id`, `variant_list`, `reference_assembly`, `checksum`,
`options`). The recipe carries no artifact root
(#126). Manifest Generation reads two options itself:
`source-reader-capability` (the reader the resolver uses; default
`opengwasdb.gwas-ssf`, and `opengwasdb.besd` for `build-ragged-besd`, which
reads one format and takes no such flag) and `variant-reference` (the Variant Reference the
resolver measures overlap against).

`besd_file_sets` is for a `build-ragged-besd` Store built from
[several BESD file sets](../release-metadata-schema.md#several-besd-file-sets). It is the path of a
TSV of `besd_prefix`, `tissue` and `indel_references` (which may be blank), one row a file set, and
Manifest Generation copies its rows into `release.yaml`. It must be the table the Acquisition
Manifest was written from, and each file's sha256 is taken from that acquisition. The
Selection takes every Analysis of each file set, because the engine builds every probe, and each Analysis id is
`<probe><id-separator><tissue>`.

### `completion`

A release that is completed against an LD reference panel declares the recipe
and the reference (#340, [ADR 0037](../adr/0037-reference-completion-replaces-its-store.md)).
One Store id is published twice: the `build` block publishes the Observed-Only
Store, and the completion phase reads that published Store and replaces it, so
no second id is minted and no `derived_from` is claimed. `src/manifest_generation/completion.py`
owns this vocabulary.

| Key | Required | Description |
|---|---:|---|
| `reference.resource_id` | Yes | A declared `ld_panel` Reference Resource (below). |
| `reference.qualification` | Yes | The owner's: `qualified`, `pending`, `hold` or `not_applicable`. |
| `reference.activation` | Yes | The panel's usability on this host: `active`, `pending` or `blocked`. |
| `command` | Yes | `complete-dense`. ADR 0037's Observed-View Check also covers the Dense Component of Hybrid Stores; this pipeline emits Dense completion only so far, which is why no other command is accepted here. |
| `options` | No | The `complete-dense` flags beside the panel, passed through verbatim (ADR 0023). `ld-panel` and `ancestry` are refused here: they are the Reference Resource's. |

The reference's *declared status* is not a key here. It is the Reference
Resource declaration's own `status` (`available`), read from its `resource.yaml`
and recorded, and it is kept apart from `qualification` and `activation`: a
declared status is neither, and a config that restates one is refused as an
unknown key.

The bundle completes its Store only when the reference is `qualified` **and**
`active`. Then `build.yaml` declares `completion_state: reference_completed`,
`build` and `complete`, and `release.yaml` carries no `derived_from`; the `build`
block is exactly the Observed-Only one, so completing a published Store
schedules no rebuild (ADR 0037 clarified by #305). Anything short of that --
`pending`, `hold`, `blocked` -- emits the Observed-Only bundle a config with no
`completion` block emits, and records why: the release notes say the recipe is
blocked, and `validation.yaml`'s `acceptance.completion_reference` carries the
declared reference with `blocked: true`. A blocked recipe is not an error: the
release is still emitted, as the Observed-Only Store it is ready to be.

What the recipe cannot contradict, each refused by name:

- a layout other than `dense` (see above);
- a `complete-dense` option naming the panel;
- the reference's `ancestry`, from its declaration, differing from
  `release_policy.selection_superpopulation`: completion imputes against a panel
  for the Store's Assigned Ancestry;
- a declaration whose `ancestry_dir` is not its `ancestry`, because
  `complete-dense` names both the panel directory and the Analyses it completes
  with one `--ancestry` (#219);
- a qualified, active reference whose declaration records no `status`: the
  status is recorded as it is, and never defaulted;
- `build.completion_state: reference_completed` with no `completion` block, and
  `observed_only` with one;
- the retired `completed_store_id` / `planned_completed_store_id` (ADR 0007's
  second id, which ADR 0037 removes).

The panel is resolved only when the reference is `qualified` and `active`. Then
its location is the `reference_resources` entry's, which preflight requires
present, and its `status`, `ancestry` and `ancestry_dir` are the declaration's,
so the recipe cannot name a panel other than the one the resource declares. A
blocked reference is never opened: its declaration need not exist, its panel
need not be present, and no panel need be declared at all -- so a blocked recipe
still emits the Observed-Only bundle on a host that has no panel.

```yaml
build:
  layout: dense
  completion_state: reference_completed
  command: build-dense-vcf
  options:
    source-reader-capability: opengwasdb.gwas-vcf
    source-assembly: hg19
    n-workers: 32
  post:
    top_hits: true
    overview: true

reference_resources:
  - resource_id: ukb-hg38-eur-ld
    kind: ld_panel
    location: /data/opengwasdb/reference/ld
    location_kind: external_directory
  # ... the ancestry mixture and the Canonical Trait Mapping Table

completion:
  reference:
    resource_id: ukb-hg38-eur-ld
    qualification: qualified
    activation: active
  command: complete-dense
  options:
    n-workers: 32
```

`ukb-hg38-eur-ld`'s declaration (`resources/reference-resources/ukb-hg38-eur-ld/resource.yaml`)
supplies its `ancestry: EUR` and `ancestry_dir: EUR`, so the emitted `complete`
block is `{"command": complete-dense, "options": {ld-panel: /data/opengwasdb/reference/ld,
ancestry: EUR, n-workers: 32}}`.

### `defaults`

| Key | Required | Description |
|---|---:|---|
| `by_study_design` | Yes | One method tier per `study_design`, each with `stored_effect_scale`, `original_effect_scale`, `original_sd_method` and `sample_size_kind`. `stored_effect_scale`, `original_sd_method` and `sample_size_kind` must be in OpenGWASDB's vocabularies (`opengwasdb.model.enums`, imported, not copied); `original_effect_scale` has no closed vocabulary. A ready Analysis whose design has no tier fails preflight. |
| `source_genome_build` | No | `GRCh37` or `GRCh38`. |
| `license`, `publication_doi`, `consortium` | No | Text. |
| `sample_size_scope` | No | OpenGWASDB's `SampleSizeScope`; default `analysis_level`. |
| `analysis_group_id` | No | Default blank. |
| `info_score_threshold` | No | The INFO floor in [0,1] a declared Analysis requests; default 0.6 (#175). |
| `maf_threshold` | No | The MAF floor in [0,0.5] each Analysis requests; absent is no MAF filter (#176). |
| `tissue`, `context` | No | The measured tissue and assay context (`plasma`, `SomaScan`), as `analyses.tsv` carries them (#300). |

A tier's `sample_size_kind` decides whether the Analysis carries case/control
counts: `case_control` keeps its `n_cases`/`n_controls` and requires both, and
any other kind leaves them blank (`analyses.tsv`'s absence rule, #133). The
tier's `stored_effect_scale` decides the SD handling instead -- a
non-quantitative scale asks for no phenotype SD and emits `binary_trait`. The
two are separate because a Source can pair them either way: ukb-b's binary
traits are on the SD scale (`units: SD`) with a case/control sample size, so its
case-control tier declares `stored_effect_scale: sd` beside
`sample_size_kind: case_control` (#289).

`source_genome_build`, `license`, `publication_doi`, `consortium`, `tissue` and
`context` are release-wide facts: an Analysis whose Source Metadata Table row
carries a value keeps it, and one whose cell is blank takes the default. A metadata
adapter never writes a collection-wide fact into the table (#283).
Each Analysis's `source_genome_build`, taken this way, is also the build its
resolver manifest row declares; the resolver is never given a `--source-build`
fallback (opengwasdb#277).

### `release_policy`

| Key | Required | Description |
|---|---:|---|
| `selection_superpopulation` | Yes | The super-population code (`AFR` `AMR` `EAS` `EUR` `MID` `NAF` `SAS`) the Selection expects, or `multi-ancestry` for a Selection that names none (#290). The `assigned_ancestry` Quality Check tests each Assigned Ancestry against it; it never moves an Analysis (ADR 0036). `multi-ancestry` makes that check `not_applicable`: the measured fit is recorded and never assigned, so the emitted Assigned Ancestry stays empty with method `unassigned` and no Analysis is excluded for ancestry. |
| `store_composition.require_maf_filtered` | No | The Store Composition Rule (ADR 0033). Needs a positive `defaults.maf_threshold`. |
| `trust_source_ancestry_without_af` | No | `true` opts in to #287's decision for sources with no allele frequencies (Sun 2018): an Analysis whose Resolution Record shows ancestry unmeasurable for that reason takes its Source Metadata Table `source_superpopulation` as Assigned Ancestry (`source_trusted_no_af`), a warning-level `assigned_ancestry` result. The record shows it only under a MAF request, so the opt-in needs `defaults.maf_threshold` (0 filters nothing): the resolver then counts every row without a usable frequency (`maf_rows_missing`), and absence is every row it read (`canonical_rows_observed`) with no ancestry site. Default `false`: such an Analysis is `ancestry_unassigned`. A measured ancestry never takes the source label, and frequencies the fit could not read (palindromic sites, unusable standard errors) are not absent. |
| `keep_unassigned_ancestry_as_warning` | No | `true` opts in to #290's decision: an Analysis the ancestry gates left unassigned (Assigned Ancestry empty in its Resolution Record, with frequencies it could read) stays in, unassigned -- Ancestry Assignment Method `unassigned`, a warning-level `assigned_ancestry` result counted in `validation.yaml` and recorded per Analysis in the Quality Check sidecar. Default `false`: it is excluded as `ancestry_unassigned`. A measured *different* super-population still excludes as `ancestry_not_eur`, and the opt-in is refused in a `multi-ancestry` Selection, which never assigns ancestry. |
| `imputation_score_declarations` | No | The reviewed per-Analysis INFO score declarations (#175). The table is the Source Collection's, so Selections may share it: a declaration may name an Analysis outside the Selection when the collection intends it (the original Source Metadata Table the snapshot's provenance checksums), and only the Selection's apply. A declaration the collection does not intend is refused, and so is one outside the Selection when that table is not on the host. |
| `maf_filter_exempt_genotyping_technologies` | No | Technologies exempt from the MAF floor (#176). Policy over a fact: an Analysis is exempt when its Source Metadata Table `genotyping_technology` is non-empty and every technology it lists is named here. The column records what the source says and never decides exemption; a blank column is never exempt, and shared code reads no source metadata file (#347). |
| `maf_filter_exempt_analyses` | No | The reviewed per-Analysis MAF-floor exemptions (#176). |
| `effect_placeholder_exclusions` | No | The reviewed effect-placeholder listing the `effect_placeholder_rows` Quality Check reads (#285). |
| `p_value_tests` | No | The reviewed per-Analysis p-value tests (opengwasdb#371, ADR 0085): a TSV of exactly `analysis_id`, `p_value_test` (`wald_1df`, `joint_2df` or `mr_mega`) and a non-empty `reason`. The resolver manifest's required `p_value_test` column takes the listed value. An unlisted Analysis is `wald_1df`, except that one whose Source Trait Label names a 2-df test or MR-MEGA is refused until the table lists it. The resolver refuses `mr_mega` unread and skips its p-value check for `joint_2df`. The rows and reasons are recorded in the resolution receipt's contract. |
| `maf_threshold_overrides` | No | The reviewed per-Analysis MAF floors that replace `defaults.maf_threshold` (opengwasdb#371): a TSV of exactly `analysis_id`, `maf_threshold` (in (0, 0.5]) and a non-empty `reason`. It needs a `defaults.maf_threshold`. An Analysis that is also MAF-exempt is refused. The rows and reasons are recorded in the resolution receipt's contract. |
| `sample_size_column_exclusions` | No | The reviewed per-Analysis sample-size-column exclusions (opengwasdb ADR 0117 decision 6): a TSV of exactly `analysis_id` and a non-empty `reason`. A listed Analysis emits `sample_size_column_exclusion_reason`, so an N-aware build stores no per-variant N for it. It decides the N column only, never whether a completion imputes the Analysis. |
| `case_count_overrides` | No | The reviewed per-Analysis `n_cases` for a source whose `n` column is the case count (opengwasdb#579; owner ruling 24 Dec 2026): a TSV of `analysis_id` (the Store's id, as for every reviewed table), `n_cases` (a positive whole number) and `reason`. The value is the Analysis's `n_cases` in `analyses.tsv`, `n_controls` stays the metadata's, and `sample_size` is `n_cases + n_controls` in the resolver manifest and `analyses.tsv`; the reasons are carried in the resolution receipt's contract. An Analysis outside the release, a bad value, an Analysis that is not case-control or has no whole-number `n_controls` (`4000.0` counts; the recorded cell is kept), or one **not** also listed in `sample_size_column_exclusions` (its `n` is not a sample size) is refused. |
| `effect_scale_decisions` | No | The reviewed per-Analysis effect scale (ADR 0046 §9, #643): a TSV of exactly `analysis_id`, `scale` (`sd`, `log_or` or `log_hazard`), `repair` (blank, or one of `source_repair.REPAIRS`), `n_cases`, `n_controls` (both blank or both positive whole numbers), `source` (non-empty) and `reason`. A listed Analysis is built on its scale through the one method tier that stores it, so a decided `log_or` takes the case-control tier's `binary_trait` and `case_control`; a log scale no tier stores (a `log_hazard` in a release of odds ratios) takes what `opengwasdb rescale-effects` writes for it, that scale on both sides with `binary_trait` and `case_control`. Its counts, when given, are `n_cases` and `n_controls`, and `sample_size` stays the metadata's. A rebuild from source therefore gives what the rescale gave: `undo_sd` is log odds with no SD. `linear_0_1`, `neff_z_to_log_or`, `per_genotype_sd_standardised` and `per_genotype_sd_lmor` need `log_or` and the counts; `or_to_log_or` needs `log_or`; `z_to_beta` needs `sd` and no counts, and builds the Analysis `declared_standardised` with `original_effect_scale` `z_score`, since its copy is per SD of the trait already. The file is also what `effect-scale-screen --decisions` reads, so the screen and the release cannot disagree. A decided repair the Analysis's Acquisition Manifest row does not carry, a repair on the row that no decision names, an Analysis outside the release, or counts given here and in `case_count_overrides` are refused; a repair is refused only for the rows a run resolves. The decisions are carried in the resolution receipt's contract, not the settings digest, so an Analysis with no decision keeps its fingerprint. OGS-00011's table is derived from `effect-scale-review/` by `derive_effect_scale_decisions`. |
| `hits_decisions` | No | The reviewed Analyses whose Top Hits by beta/SE and by P disagree and which are kept (opengwasdb ADR 0124, #643): a TSV of exactly `analysis_id`, `source` and `reason`, the format `effect-scale-screen --hits-decisions` reads. A Resolution Record that says `diagnostics.effect_consistency.hits_disagree: true` excludes its Analysis as `hits_disagree_unreviewed`, its counts in the detail, unless this table lists it. A scale decision never settles a hits hold. An Analysis outside the release is refused. |
| `reviewed_exclusions` | No | The owner's removals (#643): a TSV of exactly `analysis_id`, `source` and `reason`. A listed Analysis is excluded as `reviewed_exclusion` (category `review`), its reason and source in the detail, before anything its Resolution Record says is read, so a joint test whose hits the engine never measures goes as surely as one it measured. An Analysis it lists may have no `effect_scale_decisions` or `hits_decisions` row: one review decides each Analysis. An Analysis outside the release is refused. OGS-00011's is derived by `derive_effect_scale_decisions` from the reviews' removals and the owner's 33 joint tests, frozen in `effect-scale-review/joint-tests.tsv`. |
| `direction_checks` | No | The reviewed effect direction of each Analysis whose frequencies are the LD panel's (ADR 0046 §8, #640, #643): a TSV of exactly `analysis_id`, `source_sha256` (the sha256 of the file it is resolved from, a filled file or its repaired copy), `compared_with`, `variants`, `correlation`, `outcome` (`passed`, `failed`, `related_only` or `none_exists`), `negative_expected` (`yes` or blank), `source` and `reason`. `passed` and `failed` compare with an independent study of the same trait, and `related_only` with a related trait, not the same one; each names what was compared and a positive variant count; `correlation` is optional, in [-1, 1], and its sign is read against what it was compared with, which may itself be reversed. `related_only` also gives its correlation, and a negative one is refused unless `negative_expected` is `yes`, the reason then saying why the inverse relation is expected; the reason's words are never read for it. `negative_expected` is refused on any other row. `none_exists` leaves the three comparison cells blank. The engine marks every panel-filled Analysis `unverified`, so this table decides its `eaf_orientation` Quality Check: `passed` passes and the ancestry sidecar records `passed` with the correlation; `related_only` and `none_exists` pass and record `unverified`; `failed` excludes it as `orientation_failure`; no row, or a row for other bytes, excludes it as `orientation_unreviewed`. A study's own frequencies are the engine's to test and the table is never read for them. An Analysis outside the release is refused. |
| `ancestry_admissions` | No | The reviewed admissions of Analyses whose Source Ancestry Label disagrees with a single-ancestry Hybrid's Selection (ADR 0046 §5, #647): a TSV of exactly `analysis_id`, `source_sha256` (the sha256 of the file it is resolved from), `source` and `reason`, every cell non-empty. In a Hybrid whose `selection_superpopulation` is one ancestry, an Analysis whose label is mixed (an imprecise label other than `NR/Unknown` and `Other`, which say nothing of the sample) or translates to another super-population is excluded as `ancestry_label_unreviewed`, whatever its fit, unless its row names the file read. A row for other bytes does not admit it. An Analysis the published Store already admits is not judged again. An Analysis outside the release is refused. |
| `sample_size_overrides` | No | The reviewed total of an Analysis whose recorded `sample_size` is wrong and whose file is right (#647): a TSV of exactly `analysis_id`, `sample_size` (a positive whole number), `source` (where the corrected total was agreed) and `reason`, every cell non-empty. The value replaces the metadata's total in the resolver manifest and `analyses.tsv`, so the engine's phenotype SD (`opengwasdb/build/resolve.py`, which reads only that total) is the sample's. A case-control Analysis's cases and controls must add to it: the metadata's, or those `case_count_overrides` or an `effect_scale_decisions` row corrects. Refused: a value that repeats the recorded total, one beside a `case_count_overrides` row that derives another total, an Analysis outside the release. Carried in the resolution receipt's contract only where a release names the table, and recorded in a shared Hybrid's collection policy only then, so a collection that names none keeps its digest. A published Analysis's total is not changed here (ADR 0046 §11). |
| `sample_size_confirmations` | No | A file whose `n` the effect-scale screen flagged against its recorded total, looked at, and both found right (#647): a TSV of exactly `analysis_id`, `source_sha256` (the sha256 of the file read), `source` (non-empty) and `reason`. It settles the flag for those bytes only and changes no number. An Analysis outside the release is refused. Recorded like `sample_size_overrides`, only where a release names it. |
| `effect_scale_screen` | No | `effect-scale-screen`'s output (ADR 0046 §9): its `analysis_id`, `checksum`, `declared_scale` and `measured_status` columns are read, never `scale_status`; `n_status` and `n_reason` where the screen wrote them. See [the screen gate](#the-effect-scale-screen-gate). |
| `not_imputed` | No | The reviewed Analyses a Hybrid completion leaves Observed-Only (#618; opengwasdb #579): a JSON object of `analysis_id` to a non-empty reason, the engine's `complete-hybrid --not-imputed` file contract. It is read by its documented format (`bundle.read_not_imputed_table`), not through an engine import, and the engine reads it again when it completes (a duplicate key, a blank id or reason, or an empty object is refused). Every name must be an Analysis the release builds. The bundle carries it as `sidecars/not_imputed.json`, and `build.yaml` binds its sha256 (`not_imputed: {sha256}`). The build phase never reads it. A later `complete-hybrid` is given its staged copy as `--not-imputed` ([Not-imputed table](store-release-workflow.md#not-imputed-table)). It is declared apart from `sample_size_column_exclusions`, and neither is inferred from the other. |

#### The effect-scale screen gate

A new Analysis is resolved only on a scale verdict for the file it is read from (ADR 0046 §9). The
gate applies to a release that names `effect_scale_decisions` or `effect_scale_screen`, to a shared
Hybrid, and to every Increment. Each row the resolver manifest would carry must have one of:

- a row of the release's own, current `effect_scale_decisions`, on the scale it decides, whatever
  the screen said;
- the destination Store's published row (admitted or excluded, its published Increments folded in)
  with the same `checksum` and `stored_effect_scale`, so a rebuild from source is unaffected. Only a
  `built` or `validated` release publishes: a Candidate Bundle, an accepted release not yet built and
  an open Increment exempt nothing, not even their own rows;
- an `effect_scale_screen` row whose `checksum` is the file's sha256, whose `declared_scale` is the
  scale the row is declared on, and whose `measured_status` is `pass`.

`measured_status` is the verdict the file gave. `effect-scale-screen --decisions` settles a hold in
`scale_status` and leaves `measured_status` as measured, so a decision the screen was given, perhaps
one the release has since dropped, never stands in for one in the release's current table.

`effect-scale-screen` writes `checksum` itself, hashing the bytes as it reads them. A row with none
of these refuses the resolver manifest, naming what was found: no screen, no screen row, other
bytes, another scale or a measured verdict other than `pass`. A candidate that passes on another
scale than the release declares is refused too, so it needs an `effect_scale_decisions` row: OGS-00011's
GCST90000512 (log odds, declared `sd`) has one.

The same gate holds a new Analysis whose screen row, for the file's bytes, has `n_status` `flag`: the
file's `n` disagrees with the recorded total (ADR 0046 §9, #647). It is resolved once a reviewed row
settles which is right: a `sample_size_overrides` row correcting the total, a
`sample_size_column_exclusions` row setting the file's `n` aside, or a `sample_size_confirmations`
row finding both right for those bytes. A screen row for the bytes with no `n_status` was written
before the check and compared no `n`: it holds the Analysis as out of date until the file is screened
again. Only what the Store holds is exempt: a published row on the same bytes, never an excluded audit
row, which a re-admission is judged like a new Analysis. The screen finds the `n` column by the
engine's own header rules (`n` or `N`, never both), and the typical `n` is the median over every row.

Every reviewed table that decides one Analysis's row is declared once
(`candidate_workflow.ROW_DECISION_TABLES`, the rest in `OUTSIDE_ROW_DECISIONS` with why): the
receipt's contract records each, and `emit --from`, `bundle-check`, `release` and
`publish-increment` refuse a saved render whose rows were made under another value of any, the
screen's `n` flags included. A count that cannot stand (a total its counts do not add to, an override
that repeats it) is that Analysis's refusal, so it stops only a run that selects it.

### `region_policy`

A region-filtered release -- Chen 2023, Sun 2018 -- keeps only the regions its
policy names, and acquisition applies it: download, filter, delete the original,
recording the policy in each filtered file's lineage (ADR 0036 clarified by #300,
[region-filtered acquisition](source-connectors.md#region-filtered-acquisition)).
The policy is per release config.

| Key | Required | Description |
|---|---:|---|
| `region_policy_id` | Yes | The policy's name, recorded in lineage (`sig-trans-1mb_suggestive-leads`). |
| `association_coverage` | Yes | `signals_only`, or `cis_and_signals` to keep a cis flank around each Analysis's target. |
| `cis_flank_bp` | For `cis_and_signals` only | Bases kept either side of the Source Metadata Table's target span (`target_chromosome`, `target_start`, `target_end`); refused for `signals_only`. |
| `untargeted_keep_signals` | No; `cis_and_signals` only | `true` keeps an Analysis the Source Metadata Table gives no target span, such as a protein complex's: its signals and the QC panel are kept, and it has no cis window. Without it such an Analysis refuses the acquisition. |
| `trans_flank_bp` | Yes | Bases kept either side of every significant row outside the cis window. |
| `significant_p`, `suggestive_p` | Yes | p-values in (0, 1]; `significant_p` may not exceed `suggestive_p`. |
| `suggestive_lead_min_distance_bp` | Yes | How far apart, strictly more than, the suggestive leads kept on one chromosome are. |
| `suggestive_flank_bp`, `suggestive_min_maf` | No; both or neither | Also keep every row within this many bases of a suggestive row whose minor allele frequency is at least `suggestive_min_maf` (in (0, 0.5]), so weaker signals can be fine-mapped later. Rarer suggestive rows, and those with no frequency, keep the lead rule. The source file must have an `effect_allele_frequency` column. Completion doesn't impute these ranges: they are `suggestive_trans` regions. |
| `qc_panel_resource_id` | Yes | A declared `qc_panel` Reference Resource, whose positions every filtered file keeps so Analysis Resolution can measure ancestry and SD. Preflight requires it present. |

`association_coverage` is one of the policy's, not a free choice: the release's
top-level `association_coverage` must name the same value, because a policy is
what filters the acquisition and the bundle declares what the Store holds.

The frozen acquisition must have been filtered to exactly this policy:
preflight and rendering refuse a file whose lineage records another policy,
another QC panel sha256 or another target span, a policy declared over
unfiltered files, and region-filtered files under a config that declares no
`region_policy` ([source connectors](source-connectors.md#region-filtered-acquisition)).

### `column_map`

A release that reads its sources through the `opengwasdb.column-map` Source
Reader Capability names its Column Map, and no other release may:
`build.options.source-reader-capability: opengwasdb.column-map` and a
`column_map` block go together, and either without the other is refused.

- `builtin` is the name of a map OpenGWASDB ships (`gwas-ssf`, `finngen-r13`).
- `path` is a map file this release carries, absolute or repository-relative.
  Its file name must be a valid `column_maps/` file name (a `.toml` name of the
  Indexed Variant Subset grammar).

The resolver is passed it as `--column-map`, a built-in's name or the file's
path. `build.yaml` binds it as `column_map: {name, sha256, file}`, with no
`file` for a built-in, and a carried map is copied into the bundle's
`column_maps/`. `name` and `sha256` are what OpenGWASDB records as each
Resolution Record's `resolution_config.column_map`, so a built-in's checksum is
the file the pinned package ships. The checksum is part of the resolution
contract: a changed map makes every Resolution Record stale and the resolver
re-resolves them. The Column Map's contract and how Store Release Build uses it
are in [Source connectors](source-connectors.md) and the
[release metadata schema](../release-metadata-schema.md#column-map-binding).

### `resolver`

A release resolves with the pinned engine, and its resolver measures overlap
against the build's `variant-reference`. A release that keeps an earlier
resolution names the resolver its Resolution Records come from instead (#557):

- `executable` is the absolute path of an `opengwasdb` launcher, used
  read-only. Its install is the parent of the directory the path names, as
  written: a symlink's target does not move it. The launcher must be an
  executable file that resolves inside that install, and its `#!` line must
  name an interpreter in the install's `bin/` that is itself an executable
  file.
- `commit` is the exact 40-character commit that executable's install records
  (`direct_url.json`).
- `variant-reference` (optional) is the Variant Reference the resolver is
  passed, when it is not the build's: an older engine reads only the format it
  was released with. `build.yaml` keeps the build's own, and
  `sidecars/reference_overlap.tsv` names the one the resolver measured against.

`executable` and `commit` come together or not at all. A block with only
`variant-reference` resolves with the pinned engine against that list: a Store
whose records were resolved against it keeps it, since it is part of the
settings (#643, OGS-00011). Its Increments then resolve with a build other than
the receipt's, which is refused unless a review in
`docs/data/reviewed-resolvers.json` names both builds (ADR 0045 §1).

An explicit `null` for the block or for `variant-reference` is refused. Omit
the key instead.

The settings digest takes the engine version and the `resolve_manifest.py`
digest from that install, not from the interpreter that runs Manifest
Generation. So a run finds the checkpoint those records were resolved into and
reuses every record whose fingerprint still matches. Before the resolver starts,
the resolve stage refuses:

- a missing executable;
- a launcher that resolves outside the declared install, or whose interpreter
  is outside its `bin/` or missing;
- an install recording another commit.

The receipt is refused if the resolver's index reports another commit. The
contract adds `opengwasdb_executable`, `opengwasdb_commit`,
`resolver_variant_reference` and `resolver_variant_reference_sha256`, so
`verify` and `emit` refuse a candidate when:

- that executable is missing, resolves outside the install, or names a
  missing interpreter or one outside the install's `bin/`;
- the install records another commit or holds another `resolve_manifest.py`;
- the Variant Reference's path or bytes have changed, or the file is missing;
- the run's resolver index reports a version or commit other than the
  receipt's.

The launcher's and the interpreter's own bytes are not hashed: the identity
is the install's recorded version and commit and its `resolve_manifest.py`.

A config without the block composes exactly the settings digest and contract
it did before (`tests/release-config/test_resolver_settings_digests.py` pins
them). ADR 0035's #557 note records why this exception to the locked engine
exists: the owner's Gate A ruling of 4 Dec 2026.

### Reference Resources

`reference_resources` lists each resource the run uses: `resource_id`, `kind`
and `location` are required; `location_kind`, `version`, `status`,
`fine_group_map`, `ancestry`, `super_populations`, `genome_build` and
`variant_id_convention` are optional. A `resource_id` declared twice is
refused. Four blocks use them, by id:

- `ancestry_assignment.reference_resource_id` (required) names the ancestry
  mixture the resolver measures against: an `ancestry_mixture` resource, with a
  `fine_group_map`. The resolver's `--reference-build` is the `genome_build` of
  that resource's declaration, `resources/reference-resources/<id>/resource.yaml`,
  not of this entry; a missing declaration or `genome_build` is refused, because
  the resolver never guesses a build (opengwasdb#277).
  `liftover_chain_resource_id` (optional) names the chain the resolver lifts a
  source build that differs from that reference build with: a `liftover_chain`
  resource, whose declaration states its `from_genome_build`,
  `to_genome_build` and `sha256`. The resolver is passed `--chain-file` for its
  `location`; a chain whose `to_genome_build` is not the reference build is
  refused when the settings are composed, because that is a declaration. The
  file's own bytes are checked before the `resolve` stage starts the resolver:
  a chain that is absent, or whose `sha256` is not the declared one, refuses the
  run by name. Without a chain the resolver refuses a source on another build.
  The declared checksum is part of the resolution contract, and it is the
  declared one that the settings digest covers -- composing a run's settings
  reads no liftover chain file, so a config whose chain lives under `/data`
  still composes on a CI runner that has no `/data`.
  `maf_floor` (default 0.01), `extraction_panel` (default none) and `gates`
  (`tau` 0.50, `delta` 0.20, `n_min` 5000, `residual_max` 0.06) are passed to
  the resolver as written.
- `effect_scale_validation.reference_resources` lists `{ancestry, resource_id}`
  reference-AF resources for phenotype-SD estimation. `maf_min`, `maf_max` and
  `dispersion_max` are recorded in `sidecars/sd_estimation.tsv`;
  `dispersion_max` (default 0.5) marks a high-dispersion estimate.
- `trait_ontology_mapping.reference_resource_id` (required) names the
  Canonical Trait Mapping Table, a `trait_ontology_mapping` resource whose
  `location` is its resource directory (#286).
- `completion.reference.resource_id` names the LD panel a reference-completed
  release completes against: an `ld_panel` resource whose `location` is the
  panel root and whose declaration names its `status`, `ancestry` and
  `ancestry_dir` (#340).

Preflight requires every named resource to be present.

## Example

The OGS-00011 release (`resources/generators/gwas-catalog-eur-hybrid/release-eur-hybrid-full.yaml`),
abridged:

```yaml
release_config_version: 1
label: eur-hybrid-full
access_posture: public
description: >
  Every ready Analysis in the hybrid__European candidate pool of the EBI GWAS
  Catalog harmonised GWAS-SSF Source Collection, ...

source_collection:
  source_collection_id: gwas-catalog-ssf
  inventory:
    snapshot_id: gwas-catalog-ssf-eur-hybrid-2026-10-24
    directory: resources/inventories

selection:
  where:
    store_key: hybrid__European

build:
  layout: hybrid
  completion_state: observed_only
  command: build-hybrid
  options:
    variant-reference: /data/opengwasdb/reference/gnomad-v4-common-hg38/EUR-variants.txt.gz
    n-workers: 24
    checkpoint: true
    source-reader-capability: opengwasdb.gwas-ssf
    source-assembly: hg38
  post:
    top_hits: false
    overview: true

defaults:
  source_genome_build: GRCh38
  license: EBI GWAS Catalog terms of use
  sample_size_scope: analysis_level
  info_score_threshold: 0.6
  maf_threshold: 0.005
  by_study_design:
    quantitative:
      stored_effect_scale: sd
      original_effect_scale: sd
      original_sd_method: estimated_from_source_maf
      sample_size_kind: total
    case-control:
      stored_effect_scale: log_or
      original_effect_scale: log_or
      original_sd_method: binary_trait
      sample_size_kind: case_control

release_policy:
  selection_superpopulation: EUR
  store_composition:
    require_maf_filtered: true
  imputation_score_declarations: resources/generators/gwas-catalog-eur-hybrid/score-declarations.tsv
  maf_filter_exempt_genotyping_technologies:
    - Whole genome sequencing
    - Exome-wide sequencing
  maf_filter_exempt_analyses: resources/generators/gwas-catalog-eur-hybrid/maf-filter-exemptions.tsv
  effect_placeholder_exclusions: resources/generators/gwas-catalog-eur-hybrid/effect-placeholder-exclusions.tsv
  maf_threshold_overrides: resources/generators/gwas-catalog-eur-hybrid/maf-threshold-overrides.tsv
  p_value_tests: resources/generators/gwas-catalog-eur-hybrid/p-value-tests.tsv

reference_resources:
  - resource_id: ukb-ancestry-mixture-hg38
    kind: ancestry_mixture
    location: /data/opengwasdb/reference/ancestry-mixture/ref_freqs.hg38.tsv.gz
    fine_group_map: /data/opengwasdb/reference/ancestry-mixture/ancestry_groups.tsv
  - resource_id: canonical-trait-mapping-efo
    kind: trait_ontology_mapping
    location: resources/reference-resources/canonical-trait-mapping-efo

ancestry_assignment:
  reference_resource_id: ukb-ancestry-mixture-hg38
  maf_floor: 0.01
  extraction_panel: null
  gates: {tau: 0.50, delta: 0.20, n_min: 5000, residual_max: 0.06}

effect_scale_validation:
  maf_min: 0.01
  maf_max: 0.5
  dispersion_max: 0.5
  reference_resources: []

trait_ontology_mapping:
  reference_resource_id: canonical-trait-mapping-efo

runtime:
  cores: 64
  min_free_gb: 50

output:
  work_root: /data/opengwasdb/work/gwas-catalog-eur-hybrid
```

## From a pre-#287 generator config

| Pre-#287 key | Release config |
|---|---|
| `source.source_collection_id` | `source_collection.source_collection_id` |
| `source.inventory.{snapshot_id,path,provenance_path}` | `source_collection.inventory.{snapshot_id,directory}` |
| `source.inventory.freeze_inputs`, `source.candidates` | Gone: acquisition's passes become the Acquisition Manifest, and the candidate table becomes the Source Metadata Table, before freeze (`source_collection.connectors`). |
| `source.store_key`, `source.ancestry_group`, a legacy `selection:` block | `selection` in #283's grammar, and `release_policy.selection_superpopulation` |
| `source.imputation_score_declarations`, `source.maf_filter_exempt_*`, `source.effect_placeholder_exclusions` | `release_policy.*` |
| `store_composition` | `release_policy.store_composition` |
| `defaults.ancestry_assignment_method` | Gone: the method is the release policy's outcome, never a default. |
| `ancestry_assignment.enabled`, `effect_scale_validation.enabled` | Gone: every Analysis is resolved (ADR 0036). |
| `effect_scale_validation.{min_overlap_variants,sd_tolerance,warning_multiplier}` | Gone: read by no Python code; the resolver owns the estimate. |
| `release_kind` | Gone: read by no code (ADR 0029). |
| `association_coverage` | Kept, and now required: the Analysis Catalog reads it and opengwasdb#298 makes it a build input, and the four values are `gwas`, `cis`, `cis_and_signals` and `signals_only` (issue #341, [ADR 0040](../adr/0040-association-coverage-is-declared-in-the-release-bundle.md)). |
| `--canonical-trait-mapping-table` | `trait_ontology_mapping.reference_resource_id` |

## Pilot prefixes

A pre-#287 pilot selected a deterministic prefix with `n_analyses` ("the first
10 case-control Analyses of the pool"). The Selection grammar adds no prefix
form: a migrated pilot writes the Analyses out as an `analyses:` list. A prefix
depends on the order of the Source Metadata Table, which a re-run metadata
adapter may change, so it would select different Analyses from the same
config; a list selects the same ones until a reviewer edits it, and the
reviewer sees exactly which.
