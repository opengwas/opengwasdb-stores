# Release Bundle schema

A Store Release is defined by a small, self-contained **Release Bundle**: one
directory per Store id under `stores/`, whose files record identity, membership,
the Build Recipe, and (once built) validation evidence. The bundle is the
output of Phase B and the fixed input of Phase A; see
[`docs/spec/store-release-workflow.md`](spec/store-release-workflow.md) for the
workflow that consumes it and the ADRs it is governed by.

`bundle.check()` in `src/ogstores/bundle.py` is the **executable** definition of
a valid Release Bundle. It accumulates every registry-side error it can find
and never raises for invalid bundle content, so an author can run it and fix
everything in one pass:

```sh
pixi run bundle-check        # discovers and checks every stores/<id>/ bundle
```

The contract holds only what both workflows share and what Store Release Build
needs to consume a bundle. Manifest Generation's own rules for a candidate's
`analyses.tsv` live beside it, in `src/manifest_generation/generation_rules.py`
(#250): the columns a generator must resolve, and how it records the INFO and
MAF filters it requests. The emitter runs them before a candidate lands, and
`pixi run bundle-check` runs them with the contract over every committed bundle,
so neither escapes CI.

A Release Bundle structure is:

```text
stores/OGS-00042/
  release.yaml      identity, lineage, status, source snapshot, generation log, prose
  build.yaml        the recipe: an opengwasdb subcommand and its flags
  analyses.tsv      one row per Analysis; opengwasdb owns the shared schema
  summary.yaml      generated review view derived only from analyses.tsv
  validation.yaml   evidence, written back by the register step
  sidecars/         optional generated evidence (ancestry, SD, sparse regions, not-imputed table)
  column_maps/      the Column Map a mapped Source Collection is read through
  increments/       Increment Bundles: membership changes under the same id (ADR 0045)
```

The `store_id` is the opaque `OGS-` identifier (ADR 0022). It is the directory
name here and the directory name under the artifact root. In the built Store's
manifest it is the `store_id`, and the `release_id` of an Observed-Only release.
A release that completes its own Store keeps `store_id` as the id once
completed, and the completed Store carries `release_id` `<id>-completed`: a new
release of the same Store (ADR 0037, opengwasdb ADR 0011). A two-id
Reference-Completed child (ADR 0007) is the exception: its id is the
`release_id`, and the `store_id` is its parent's. There is no Store Family tier:
the `OGS-` id is the only identifier (ADR 0028).

A served `release_id` names one content for good (ADR 0045, amendment of
17 Dec 2026). A rebuild whose content may change declares
`release_revision: N` in `build.yaml`, and its Stores take `<id>-rN` and, once
completed, `<id>-rN-completed`; the Store and Analysis IDs are kept.
`ogstores.release_identity` is the one place these identities are allocated,
and `register` refuses a staged Store whose `release_id` the Store has served,
in its registered Validation Record or an archived one, whatever its content
(#627; the rules are in the Store Release workflow spec).

Large Release Artifacts live outside this repository, at a path that is a pure
function of the identifier:

```text
<artifact-root>/OGS-00042/
  source/                   acquired or filtered source files
  work/                     checkpoints, scratch, logs
  work/analyses.tsv         derived build manifest (exclude_from_build rows dropped)
  records/<step>.json       one per executed step
  store.opengwasdb          the Store Release
  store.opengwasdb.partial  transient staged destination
<artifact-root>/by-label/   generated symlinks
```

The artifact root is **deployment configuration, not a bundle field**: a bundle
is immutable once accepted, so committing an absolute path into it would bind
that bundle to one machine. `paths.artifact_root()` resolves it, highest
precedence first, from a workflow `--config artifact_root=`, the
`OPENGWASDB_ARTIFACT_ROOT` environment variable, the tracked `ogstores.yaml`,
then the built-in default (`/data/opengwasdb/stores-0.4.0` since #602). A Build Recipe must not
declare an `artifacts` block (issue #126).

## A minimal valid Release Bundle

Following only this document, the three files below produce a bundle that
passes `bundle.check()`:

```text
stores/OGS-99001/release.yaml
```

```yaml
store_id: OGS-99001
label: example-release
access_posture: public
status: candidate
created_at: '2026-01-01T00:00:00Z'
source_snapshot_id: example-source-2026-01-01
description: 'A minimal Release Bundle authored from the schema documentation.'
generator:
  commands:
    - Rscript resources/generators/example/generate.R --mode=emit
```

```text
stores/OGS-99001/build.yaml
```

```yaml
store_id: OGS-99001
layout: dense
completion_state: observed_only
build:
  command: build-dense-vcf
  options:
    source-reader-capability: opengwasdb.example
    source-assembly: hg38
post:
  top_hits: true
  overview: true
```

```text
stores/OGS-99001/analyses.tsv   (tab-separated; header plus at least one row)
```

```text
analysis_id	source_label	analysis_label	source_file	checksum	checksum_algorithm	source_genome_build	license	trait_ontology_mapping_method	assigned_ancestry	ancestry_assignment_method	original_effect_scale	original_sd_method	stored_effect_scale	sample_size_kind	sample_size_scope	sample_size
EXAMPLE-0001	Example trait	Example trait	/data/opengwasdb/example/source.tsv.gz	e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855	sha256	GRCh38	Example terms of use	unmapped	EUR	source_trusted_no_af	sd	declared_standardised	sd	total	analysis_level	1000
```

That covers every column this document marks Yes. A `candidate` release needs
no `validation.yaml`; a `built` or `validated` release does (see
[`validation.yaml`](#validationyaml)). A `reference_completed` release either
completes its own Store under its id, and declares both a `build` and a
`complete` block (ADR 0037), or is a two-id child that declares
`derived_from: OGS-00042` in `release.yaml` and a `complete` block instead of
`build` (ADR 0007).

## Pipeline stages

Phase B — what produces a bundle — is described here only in outline; the
canonical command log for each release is recorded in
`release.yaml:generator.commands`. A Manifest Generator conventionally has five
stages:

| Stage | Purpose | Typical inputs | Outputs |
|---|---|---|---|
| `discover` | Snapshot available upstream analyses and files. | Source inventory, GWAS Catalog studies table, source `meta.yaml`, provider APIs. | Raw candidate records and source-file locations. |
| `select` | Apply the Store Release's inclusion rules. | Candidate records, generator config, priority lists, publication/analyte filters. | Selected Analysis set for a proposed Store Release. |
| `derive` | Add authoritative analytical metadata and generated evidence. | Selected rows, provider metadata resolvers, source files, OpenGWASDB readers, reference resources, Ensembl, checksums. | Resolved `analyses.tsv` columns and sidecar evidence. |
| `emit` | Write a reproducible release bundle. | Resolved rows, sidecars, build choices, generator provenance. | `release.yaml`, `analyses.tsv`, `build.yaml`, `validation.yaml`, sidecars. |
| `accept` | Check that the bundle is complete enough to build. | Release bundle, schema checks, lightweight source/readability checks. | Updated `validation.yaml` and release status. |

Metadata resolution and summary-statistics reading are orthogonal concerns. A
Source Collection chooses a provider-specific metadata resolver for study tables,
APIs, or endpoint manifests, and separately declares an OpenGWASDB Source Reader
Capability for source data. The resolved metadata shape is common even when the
provider and source format differ.

## `release.yaml`

Registry identity and provenance. Never read by `opengwasdb`. Required for an
accepted Release Bundle; a candidate may leave lifecycle timestamps null.

The file trims to identity, lineage, Release Status, creation time, source
snapshot identity, the generation command log, and the prose that explains the
Store Release (issue #136, [ADR 0029](adr/0029-release-identity-file-trimmed.md)).
Issue #137 removed the one-time `migration` provenance block
([ADR 0030](adr/0030-artifact-path-is-the-identifier-migration-retired.md)); the
published artifact path is now a pure function of the identifier.

| Field | Required | Description |
|---|---:|---|
| `store_id` | Yes | Opaque `OGS-` 5-digit identifier (ADR 0022): the directory name under `stores/`, and must match it. |
| `label` | Yes | Source-natural display name; provenance, never an identifier (ADR 0022). |
| `association_coverage` | Yes | What associations the Store holds, in one vocabulary shared with opengwasdb: `gwas` (genome-wide), `cis` (a cis window around each Analysis's target only), `cis_and_signals` (a cis window plus significant signals elsewhere) or `signals_only` (significant signals and their flanks, no cis window). It replaced `full_gwas` and `cis_plus_signals` (issue #341, [ADR 0040](adr/0040-association-coverage-is-declared-in-the-release-bundle.md)). `bundle.check()` refuses any other value and a value that is not a string, and `Bundle.association_coverage` raises rather than answering a default, because the Analysis Catalog shows it and counts Analyses by it. It is also the value `plan()` passes to a Ragged build as `--association-coverage` (issue #341), so it is declared, never inferred from the Store Layout. A Dense or Hybrid release can carry only `gwas`, and `bundle.check()` refuses any other value there (opengwas/opengwasdb#298). A region-filtered release declares `cis_and_signals` or `signals_only` and must agree with its `region_policy.association_coverage`. Every committed bundle declares it. |
| `access_posture` | No | Declared availability category: `public`, `controlled`, or `embargoed`. The one store-level fact the retired Store Family tier genuinely declared (ADR 0028); every committed bundle declares it, but it is descriptive rather than structurally required. |
| `status` | Yes | Registry lifecycle state: `candidate`, `accepted`, `built`, `validated`, `superseded`, or `withdrawn`. |
| `trial` | No | Whether this is a Trial Store Release: a deliberately small Store Release used to exercise a Source Collection, Source Format or Store Layout (issue #321). Absent means `false`. Only a YAML boolean is accepted. The registry's YAML loader follows YAML 1.1, so the unquoted spellings `true`, `yes` and `on` (and `false`, `no`, `off`) are booleans; a quoted `trial: "yes"` is a string and `trial: 1` is a number, and `bundle.check()` refuses both. A reader that does not gate on `check()` refuses them too rather than reading them as `false`: the Analysis Catalog's serving policy excludes every Trial Store Release, and a coerced value would serve one. |
| `derived_from` | No | Parent `store_id` when this release derives from another release, and the parent must be a registered Release Bundle. A two-id Reference-Completed release names its Observed-Only parent here (ADR 0007); a Reference-Completed release without it completes its own Store (ADR 0037). |
| `superseded_by` | No | The `store_id` of the Store Release that replaced this one, which must be an `OGS-` id naming a registered Release Bundle. Required on a `superseded` release and refused on any other Release Status, because it names what a reader of the old identifier is sent to (issue #321, #323). It is a fact about the release, not a serving decision (ADR 0008). |
| `created_at` | Yes | Timestamp when the candidate bundle was generated. |
| `accepted_at` | No | Timestamp when the bundle was accepted as the release input record. |
| `source_snapshot_id` | Yes | Dated or provider-native source snapshot used for this release, for example a GWAS Catalog studies-table release date. |
| `source_snapshot` | No | Source snapshot identity detail. For a BESD release: `besd_prefix` and `source_genome_build` -- the prefix of the file set `build-ragged-besd` reads and the recipe's `source-build`, or `besd_file_sets` in place of `besd_prefix` for [several file sets](#several-besd-file-sets) (issue #134 records the legacy releases' prefix as an unverified path, a known integrity gap; a release generated by the pipeline records each member's size and sha256 in its frozen Acquisition Manifest instead, #291). For a provider-manifest release: `manifest_url`, `manifest_sha256`, `manifest_size_bytes`, `manifest_etag`, `manifest_last_modified`. |
| `generator` | Yes | How the bundle was produced; a mapping. |
| `generator.version` | No | Generator package version, git commit, or script hash. A value beginning `sha256:` must carry a valid 64-hex digest. |
| `generator.commands` | Yes | The **executed** command log: a non-empty list of non-empty strings, the commands that produced the bundle, in the order they ran. A log, not a prediction (issue #136). |
| `description` | Yes | Short human-readable release description. |
| `notes` | No | Free-text release notes. |

`bundle.check()` requires exactly the keys marked Yes above and rejects a
`generator` that is not a mapping or whose `commands` is empty. It holds
`association_coverage` to its four-value vocabulary (issue #341, ADR 0040), and
the descriptive facts the Analysis Catalog's serving policy reads (ADR 0008) to
a checked shape: `trial` must be a YAML boolean, and absent means `false` (a
quoted `trial: "yes"` or a numeric `trial: 1` is refused, and `Bundle.trial`
raises rather than answer `false`); and
`superseded_by` is present on exactly the `superseded` releases, and names a
registered Release Bundle, like `derived_from` (issue #321). Release Status
transitions are a separate, optional check (`validate_status_transition`): the
legal lifecycle graph is `candidate -> accepted -> built -> validated ->
{superseded, withdrawn}` with `withdrawn` reachable from every state. See the
workflow specification's "Status lifecycle and transitions".

For a BESD build (`build-ragged-besd`), `source_snapshot` must hold either
`besd_prefix`, a non-empty string, or `besd_file_sets`, below; the referenced files are deliberately
not inspected, because monolithic BESD source identity is an unverified host
path prefix (issue #134, a known integrity gap).

<a id="besd-file-sets"></a>
**BESD file sets (#291): identity, resolution and verification.** This is the one
normative definition; the connector contract and the eQTLGen section link here.
A BESD file set is `.besd`, `.epi` and `.esi` under one prefix, and holds an
Analysis per probe. Its identity is each member's own size and sha256, recorded in
the Acquisition Manifest's `members` ([columns](spec/source-connectors.md#acquisition-manifest)),
with the `.besd` member's size and sha256 standing for the set in the single-file
`bytes` and `sha256` columns; no composite checksum exists. The
resolver manifest declares each Analysis with `source_reader_capability`
`opengwasdb.besd`, `source_file` the file set's prefix (no `.besd`, `.epi` or
`.esi`) and a `source_probe_id` column naming its `.epi` probe. The column is
required for a BESD row and refused for any other, and is blank everywhere else.
`checksum` and `size_bytes` are the `.besd` member's. Preflight holds every
member the Acquisition Manifest records to its recorded size and names a missing
or resized one. Because the
prefix is not a file, a Resolution Record binds `fingerprints.source_member_files`
(each member's `bytes` and `mtime_ns`) and `resolution_config.source_probe_id`
instead of a source file's size and mtime, and Manifest Generation holds them
against the files as they are when it verifies a record and when it preflights
the frozen inventory. The resolver's `index.json` also gains
`source_measurements`: one entry per file set measured in that invocation
(`measurement_id`, `source_file`, `source_genome_build`, the `analyses` that
share it, and an `error` when the set could not be read), each measured once and
shared by its probes' records (`diagnostics.ancestry_measurement_id`). It is
absent when every record resumed. The release's `source_snapshot.besd_prefix` and
`source_genome_build` are rendered from the resolver manifest's prefix and the
recipe's `source-build`; the pipeline's reader for `build-ragged-besd` is
`opengwasdb.besd`, which the recipe cannot name because options pass to the
command verbatim.

<a id="several-besd-file-sets"></a>
**One Store from several BESD file sets (#742).** A study published as one file set a
tissue is one Store, built by `build-ragged-besd --file-sets` (opengwasdb 0.60.0, ADR 0130
there). Its `release.yaml` lists them in place of `besd_prefix`:

```yaml
source_snapshot:
  source_genome_build: hg38
  besd_file_sets:
    - besd_prefix: /data/opengwasdb/raw/gtex-v10-eqtl/Liver
      tissue: Liver
      indel_references: /data/opengwasdb/raw/gtex-v10-eqtl/Liver.indel-references.tsv.gz
      sha256: {besd: 0c90b887..., epi: ..., esi: e1b2d8d4..., indel_references: b9b580c7...}
```

`besd_prefix` is an absolute path, and no prefix or tissue is listed twice. `indel_references`
is optional. `sha256` has every file's, taken from the acquisition, and the build checks each
before it reads them: with a file that was replaced, or is another tissue's, it would succeed
and give wrong values. An Analysis is a probe in a tissue, and its id is `<probe><separator><tissue>`:
the recipe must declare `id-separator`, because the engine's default, `::`, is
not allowed in an `analysis_id` here (#319). The recipe may not also set `tissue` or
`indel-references`, which each file set has its own of, `chain-file` or `sample-size-table`, which the
engine does not take with several, or `file-sets`, which the plan adds. The engine reads the list as a
table, so the workflow writes it to `<artifact-root>/<store_id>/work/besd_file_sets.tsv` before the
build, and again if the list has changed when the build starts. A runtime without `--file-sets` is refused before anything runs.

## `analyses.tsv`

One row per Analysis, tab-separated. This is the membership record: the exact
set of Analyses in the release. The shared interpretation-bearing core schema is
owned by OpenGWASDB (ADR 0017); the registry may add registry-only columns
needed to locate source files, record checksums, carry licence/publication
provenance, or explain inclusion decisions. `bundle.check()` delegates the
shared contract to the pinned `opengwasdb.model.analyses` module and adds
registry-owned vocabularies on top.

Use empty strings for unknown optional values in TSV. Values are resolved after
applying generator config defaults, even when that repeats store-level metadata.

### Column classes

| Class | Owner | Where used | Examples |
|---|---|---|---|
| Shared core | OpenGWASDB | Release manifests and built stores. These columns carry interpretation-bearing Analysis metadata. | `analysis_id`, `analysis_label`, ontology fields, ancestry fields, effect-scale fields, sample-size fields, INFO policy fields (`info_score_threshold`, `imputation_score_column`, `imputation_score_kind`, `imputation_score_provenance`), the MAF floor (`maf_threshold`), Attribution Metadata (`license`, `publication_doi`, `publication_pmid`, `consortium`, `first_author`). |
| Registry-only | Store registry | Release manifests only. These columns locate source inputs, record provenance, or explain inclusion. | `source_analysis_id`, `source_label`, `source_file`, `source_bundle_id`, `checksum`, `checksum_algorithm`, `size_bytes`, `analysis_group_id`, `inclusion_reason`, `exclude_from_build`, `trait_ontology_mapping_method`. |
| Store-only | OpenGWASDB | Built stores only. These columns are produced during or after the build and therefore do not appear in accepted release manifests. | `completed_against`, reference-completion quality rollups, store artifact diagnostics, the five `effect_consistency*` columns (opengwasdb#510). |

Builders may ignore registry-only columns after using them to locate inputs.
Store-only columns must not be required before the build has run.
`exclude_from_build` is the exception that is enforced rather than merely
ignored: the registry materialises a derived build manifest with every excluded
row removed and points the builder at it, so `opengwasdb` never sees an excluded
row at all ([ADR 0025](adr/0025-registry-filters-excluded-analyses.md)).

A bundle's header carries these columns:

```text
analysis_id  stored_effect_scale  sample_size_kind  sample_size_scope
sample_size  original_effect_scale  original_sd_method
ancestry_assignment_method  assigned_ancestry
```

The first eight are OpenGWASDB's required set, which `bundle.check()` enforces
through the pinned shared schema. `assigned_ancestry` is added by the registry
and required by Manifest Generation's rules, which also require
`ancestry_assignment_method`, `stored_effect_scale` and `original_sd_method`
(#250). `bundle.check()` enforces the shared required set, the retired-column
list, and the ancestry vocabulary, case/control-count, and checksum rules
below. The `Required` column in the reference table is the
broader authoring convention for a complete bundle — columns marked Yes that
`check()` does not itself demand (`analysis_label`, `source_label`, `source_file`,
`checksum`, `source_genome_build`, `license`, `trait_ontology_mapping_method`)
are what a reviewer and the pinned OpenGWASDB schema expect to see populated.
Every required column must also be non-empty on every row, except
that a release Store Release Build will not build and the two legacy trial
releases `OGS-00001` and `OGS-00002` may leave required Analysis values blank
(issue #134; see "Blank required values" below).

`bundle.check()` **rejects** any column named by the pinned upstream
`RETIRED_ANALYSIS_COLUMNS` list: `phenotype_id`, `phenotype_label`, `trait_id`,
`gene_id`, `gene_name`. The upstream schema is the single retired-column
contract; the registry does not keep its own copy. It also **rejects** any
`analysis_id` outside `^[A-Za-z0-9][A-Za-z0-9._-]*$`, because the
[Analysis Catalog](adr/0039-analysis-catalog.md) addresses an Analysis
`<store_id>:<analysis_id>` and a client must be able to
split that on `:` into its two parts (issue #319; see "Legacy `analysis_id`
values" below). A Trait Ontology Mapping
carries an ontology term and its trait label, never a gene identifier with an
authority name standing in for the label: gene/target identity is annotation
(`analysis_label` for a single-target Analysis; `trait_chr`/`trait_bp` and the
target sidecar for the target itself). `bundle.check()` rejects a gene- or
protein-shaped `trait_ontology_id` (Ensembl, HGNC, Entrez/NCBI Gene, UniProt)
and the matching authority name in `trait_ontology_label` (issue #141). It
checks each term of a list, so a gene identifier cannot hide behind an ontology
term. The label is checked whole and never split, because a term's own label
may contain a comma (`osteoarthritis, hip`).

One split rule serves the contract and Manifest Generation alike
(`trait_ontology_id_terms`): split on every comma and strip each part. A value
is in canonical form only when its parts are all CURIEs and rejoining them with
`", "` gives the value back, so `EFO:1,EFO:2`, padding and empty terms are
refused.

`bundle.check()` also rejects a `trait_ontology_id` term that is not a CURIE,
such as a raw `http://` URI (#286), in every bundle, buildable or not.
`OGS-00011`, accepted before this check with raw EFO and ORDO URIs in 2,972
rows, was tolerated by name until #478 re-emitted it with CURIEs.

### Column reference

| Field | Required | Description |
|---|---:|---|
| `analysis_id` | Yes | Stable registry Analysis ID. Usually source-derived unless the source lacks stable IDs. It is one path segment matching `^[A-Za-z0-9][A-Za-z0-9._-]*$`: the Analysis Catalog ([ADR 0039](adr/0039-analysis-catalog.md)) names an Analysis `<store_id>:<analysis_id>`, so the value must never contain `:`, and it is also the filename of the resolver's per-Analysis record (issue #319). Each id is on one row only, excluded rows included: `bundle.check()` names the rows of an id listed twice (#643). |
| `source_analysis_id` | No | Upstream analysis identifier, such as a GCST accession or OpenGWAS ID, when the Source Collection provides one. |
| `source_label` | Yes | Upstream trait or phenotype label preserved as source provenance. Registry-only; kept separate from `analysis_label` even when both hold the same source text. |
| `analysis_label` | Yes | Free-text, non-unique display label for the Analysis, carried into the built store. Typically the same source text as `source_label`; for a single-target gene-centric Analysis it is the resolved gene symbol, and for an aggregate assay it is the SomaScan SeqId, SomaLogic's stable assay identifier (issue #141). |
| `trait_ontology_label` | No | Human-readable label of the ontology term itself that `trait_ontology_id` identifies, exactly as the defining ontology or controlled vocabulary names it — for example `carnitine measurement` (`EFO:0010469`) or `multiple sclerosis` (`MONDO:0005301`). It is never an identifier-authority or vocabulary label such as `Ensembl`, `EFO`, `MONDO`, or `OBA`: those name the vocabulary, not the Trait, and `bundle.check()` rejects an authority-name label (issue #141). Named `trait_ontology_name` before OpenGWASDB ADR 0034. |
| `trait_ontology_id` | No | Ontology or controlled-vocabulary identifier for the analysed Trait, when available. CURIE format, for example `EFO:0001073`, `OBA:VT0001253` or `Orphanet:101960`; blank when unmapped. When the source maps the Trait to several terms, the CURIEs are joined by exactly `", "` in the source's order (`MONDO:0005150, EFO:1001492`), and `trait_ontology_label` keeps the source's label verbatim: labels are not split per term, because a term's own label may contain a comma (#286). Never a URI. Never a gene or protein identifier: `bundle.check()` rejects Ensembl, HGNC, Entrez/NCBI Gene, and UniProt identifiers, bare or authority-qualified (issue #141). Not required to be unique. |
| `trait_ontology_mapping_method` | Yes | Controlled value describing how `trait_ontology_id`/`trait_ontology_label` were resolved: `source_provided`, `canonical_table_lookup`, or `unmapped`. The #130 `external_authority_lookup` value is retired: gene/target identity is annotation, not a Trait Ontology Mapping (issue #141). Registry-only. |
| `source_file` | Yes | Source file or filtered source file consumed by the builder. Omitted in legacy monolithic BESD releases (`OGS-00001` and `OGS-00002`), where source identity is currently recorded only as an unverified path prefix (a known integrity gap tracked in issue #134). |
| `source_reader_capability` | No | The OpenGWASDB reader that consumes `source_file` (for example `opengwasdb.gwas-ssf`). The builder reads it per row and falls back to the Build Recipe's `source-reader-capability` when absent. Required on any row with a numeric `info_score_threshold`. `opengwasdb.column-map` reads the row through the bundle's Column Map, which the Build Recipe must then bind, and which the resolver and every build command are passed as `--column-map` with its checksum checked at each use; see "Column Map binding" and its checksum contract. |
| `source_bundle_id` | No | Identifier for a multi-file Source Bundle when one file is insufficient. |
| `checksum` | Yes | Checksum for `source_file` or source bundle manifest. Omitted in legacy monolithic BESD releases (`OGS-00001` and `OGS-00002`; known integrity gap tracked in issue #134). When both `checksum` and `checksum_algorithm` are present, `bundle.check()` validates the digest length for `md5` (32), `sha1` (40), or `sha256` (64) hex; an unsupported algorithm is rejected. |
| `checksum_algorithm` | Yes | Algorithm used for `checksum`, for example `sha256`. |
| `size_bytes` | No | File size in bytes. |
| `source_genome_build` | Yes | Genome build of source coordinates for this Analysis. |
| `license` | Yes | Licence or usage terms after applying source defaults and row overrides. Where the release config names a Licence Table (`source_collection.licences`, #647), it is the study's licence identifier from that table, such as `CC0-1.0` or `EMBL-EBI-Terms-of-Use` (`resources/annotations/licences/terms.tsv`). Attribution Metadata: carried into the built store, since a store that cannot be legally used or cited has failed self-containment even when its statistics are perfectly interpretable. |
| `publication_doi` | No | DOI for compact bibliographic provenance. |
| `publication_pmid` | No | PMID for compact bibliographic provenance. |
| `consortium` | No | Consortium or provider label when DOI/PMID is not enough for provenance. |
| `first_author` | No | First author for compact bibliographic/attribution provenance. |
| `source_ancestry_label` | No | Upstream ancestry/population label, preserved as provenance. |
| `assigned_ancestry` | Yes | Registry-normalised ancestry used for store inclusion and routing, from the ancestry mixture's super-population vocabulary (`AFR`, `AMR`, `EAS`, `EUR`, `MID`, `NAF`, `SAS`). Empty means unassigned. A free-text Source Ancestry Label such as `European` is **not** valid here; `source_ancestry_label` preserves that provenance separately. `bundle.check()` rejects any other value. |
| `ancestry_assignment_method` | Yes | Controlled value: `af_assigned`, `source_fallback`, `source_trusted_no_af`, or `unassigned`. |
| `original_effect_scale` | Yes | Controlled value for upstream effect units, such as `sd`, `cm`, `logOR`, or another approved vocabulary item. |
| `original_sd` | For a rescaling `original_sd_method` | Source-provided or estimated phenotype SD on the original scale. Empty for binary traits or unavailable values. For a rescaling `original_sd_method` (`source_provided`, `estimated_from_source_maf`, `estimated_from_reference_maf`, `estimated_from_beta_distribution`) it is the SD every standard error of the Analysis was divided by, and the Store records it in its own `analyses.tsv`, finite and positive: `opengwasdb validate` fails a row with such a method and a blank, non-finite or non-positive `original_sd` (`analyses.original_sd_recorded`, opengwasdb#366, ADR 0084), at every `format_version`. Run over every published Store's `analyses.tsv`, the rule fails exactly OGS-00006, OGS-00024, OGS-00025 and OGS-00026, on every row (4,443), and no other Store. |
| `original_sd_method` | Yes | Controlled value describing `original_sd`: `declared_standardised`, `source_provided`, `estimated_from_source_maf`, `estimated_from_reference_maf`, `estimated_from_beta_distribution`, `binary_trait`, or `unavailable`. |
| `stored_effect_scale` | Yes | Controlled value for the effect scale stored by OpenGWASDB for this Analysis: `sd`, `log_or`, or `log_hazard`. Every SSF row declares its own: `build-ragged-ssf` no longer takes `--stored-effect-scale`, and refuses a row whose scale is missing or unknown, so a Build Recipe names no `stored-effect-scale` option. Every builder refuses an `sd` row unless its `original_sd_method` is a rescaling method (`source_provided`, `estimated_from_source_maf`, `estimated_from_reference_maf`, `estimated_from_beta_distribution`) or `declared_standardised`, and `validate` fails a Store holding one (`analyses.sd_scale_standardised`, at every `format_version`); a method written `NA`, `.` or blank space counts as blank. Run over every published Store's `analyses.tsv`, this rule fails none. |
| `sample_size_kind` | Yes | `total`, `case_control`, `effective`, or `variant_level`. Accepted build rows must not use `unknown`. |
| `sample_size_scope` | Yes | `analysis_level` or `variant_level`. Use `variant_level` when N differs per SNP in the source file. |
| `sample_size` | Yes | Scalar study N for this Analysis. When source N differs per SNP, use the study's maximum N. |
| `n_cases` | No | Case count for binary traits, or event count for time-to-event traits. Required when the Analysis's method tier declares `sample_size_kind = case_control`; blank (not `0`) when `sample_size_kind` is not `case_control`. The effect scale does not decide this: ukb-b's binary traits are on the SD scale and still carry their counts (#289). |
| `n_controls` | No | Control count for binary traits, or non-event/comparison count for time-to-event traits when reported by the source. Same absence rule as `n_cases`. |
| `analysis_group_id` | No | Grouping key for analyses sharing a publication, analyte panel, phenotype batch, or source bundle. |
| `inclusion_reason` | No | Short reason this Analysis was selected. |
| `info_score_threshold` | No | Optional per-Analysis requested imputation INFO/R² floor in `[0,1]`. A numeric value (including `0`) is emitted only alongside the complete declaration triple below and only on resolver evidence: the record reports `info_score_state` `disabled` (explicit zero) or `filtered` (positive floor), `info_rows_usable > 0`, and a fingerprint that still binds the declaration. Literal `NaN` means unavailable -- no approved declaration, a legacy record without the diagnostics, or unusable evidence. A source MAF/EAF or a lookalike `INFO` header is not evidence of imputation quality. This value alone does not imply any variants were filtered. Manifest Generation's rules reject a numeric threshold without the complete triple. Omission remains valid for older bundles. |
| `imputation_score_column` | No | Exact, case-sensitive source column name the declaration cites as the imputation score. Emitted only with a numeric `info_score_threshold` and the other two triple columns; empty otherwise. |
| `imputation_score_kind` | No | `imputation_info` or `imputation_r2`. Manifest Generation's rules reject any other non-empty value. |
| `imputation_score_provenance` | No | Independent provider semantic evidence (for example a provider data dictionary) for the declared column. A header guess, the column name itself, or MAF/EAF is not provenance. |
| `maf_threshold` | No | Optional per-Analysis MAF floor in `[0, 0.5]`; `0` disables filtering and literal `NaN` means no MAF filter. A numeric value is emitted only on resolver evidence: the record reports a usable `maf_state` (`disabled` for an explicit zero, `filtered` for a positive floor) and the per-Analysis fingerprint still binds the same value. Every other Analysis -- no configured default, a MAF-exempt genotyping technology, a legacy record without the diagnostics, or a changed fingerprint -- emits literal `NaN`. The frequency is the reader's `af_alt` (GWAS-SSF `effect_allele_frequency`); `MAF = min(af, 1 - af)`. A row whose `af` is missing, non-finite or outside `[0, 1]` is retained, not dropped. Manifest Generation's rules reject any non-`NaN` value outside `[0, 0.5]`. This value alone does not imply any variants were filtered. Omission remains valid for older bundles. |
| `eaf_source` | No | Whose allele frequencies the Analysis's source holds (opengwasdb ADR 0123, #643): `study`, or `reference_panel` for a source some or all of whose frequencies are the LD panel's (#640): a file `panel-frequency` filled wholly, and one it completed with `--fill-gaps`, which keeps the frequencies the file reports (marked `reported`) and takes the panel's for the rest. The engine records only these two values, so a partly filled file is never the study's own, and is treated exactly as a wholly filled one. A blank cell, and a bundle without the column, mean `study`. Manifest Generation writes the column only when some row is `reference_panel` (read from the `<id>.frequency.json` record beside its file), so every other bundle is what it was. A `reference_panel` row's Assigned Ancestry is its publication's (`source_superpopulation`), its `ancestry_assignment_method` is `source_trusted_no_af` (never `af_assigned`: its frequencies cannot test its ancestry), an SD estimated from frequency is `estimated_from_reference_maf`, and a wholly filled file's `maf_threshold` is the 1% observed floor (`0.01`) unless `release_policy.maf_threshold_overrides` gives another; a `--fill-gaps` file keeps the release's ordinary floor (owner's decision, 27 December 2026; ADR 0046 §8). A repaired copy of a filled file is `reference_panel` too: the record beside its original, which the copy's Acquisition Manifest lineage names by checksum, says so. The resolver manifest carries `eaf_source` and `assigned_ancestry` for the same rows, and `opengwasdb validate` fails a contradicting row (`analyses.eaf_source`) and warns on a panel row (`eaf_orientation.panel_frequencies`). |
| `p_value_test` | No | The test the Analysis's source `p_value` comes from, one of `wald_1df`, `joint_2df` or `mr_mega` (opengwasdb ADR 0085, #371, #510). Every bundle Manifest Generation emits from #563 carries it, from `release_policy.p_value_tests`: a listed Analysis takes its reviewed value and an unlisted one is `wald_1df`. The derived build manifest keeps the column, so every builder that checks effect consistency reads it: `joint_2df` skips the check (`skipped: joint_test_p_value`), `mr_mega` refuses the Analysis unread, and `wald_1df` is checked. The column is optional in a build manifest, where a blank cell is checked as `wald_1df`, so a bundle emitted before it builds as it did. |
| `effect_consistency` | Store only | The build's check of each stored z against its source's own p-value (opengwasdb spec §7a, §9.2, #510): `passed` or `skipped` on every row, never written as `refused` (validation fails a release that records it). All five `effect_consistency*` columns are present on a Store built since #510 and absent on one built before; a bundle never carries them. |
| `effect_consistency_reason` | Store only | When `skipped`, one of `no_source_p_value`, `all_se_from_p_value`, `too_few_rows` or `joint_test_p_value`; blank on a pass. |
| `effect_consistency_median_abs_delta` | Store only | A finite float: the median \|log10 p implied by beta/se − log10 p reported\|; blank when skipped. |
| `effect_consistency_median_delta` | Store only | A finite float: the median signed difference; blank when skipped. |
| `effect_consistency_n` | Store only | A positive integer: the source rows the medians were taken over; blank when skipped. |
| `effect_consistency_n_hits_z`, `effect_consistency_n_hits_p` | Store only | The source rows significant at 5e-8 by beta/SE and by the source's own P (opengwasdb ADR 0124, #643); blank when not scanned. These six scan columns and `se_from_p_value` are present on a Store built by an engine that writes them and absent on an older one; a bundle never carries them, and a splice keeps a blank cell blank. |
| `effect_consistency_n_z_only_far`, `effect_consistency_n_p_only_far` | Store only | Of those, the rows significant by one test whose other test is far from it; blank when not scanned. |
| `effect_consistency_n_rows_scanned` | Store only | The usable source rows the scan read; blank when not scanned. |
| `effect_consistency_hits_disagree` | Store only | `true` or `false`: whether the Top Hits by beta/SE and by P disagree. Manifest Generation holds an Analysis whose Resolution Record says `true` (`diagnostics.effect_consistency.hits_disagree`) unless `release_policy.hits_decisions` lists it ([exclusions sidecar](#exclusions-sidecar), `hits_disagree_unreviewed`); a build of a kept one warns `effect_consistency.hits_disagreement`. |
| `se_from_p_value` | Store only | The fraction of scanned rows whose SE was derived from P; blank when not scanned or not recorded. |
| `exclude_from_build` | No | `true` only for rows retained for audit but intentionally skipped by the build. The registry honours it at build time: it materialises a derived build manifest (`<artifact-root>/<store-id>/work/analyses.tsv`) with every `true` row removed and points the builder at that, so `opengwasdb` never sees an excluded row. The row itself stays in the committed bundle, with its `inclusion_reason`, as the audit record of why the Analysis is absent. See [ADR 0025](adr/0025-registry-filters-excluded-analyses.md). |
| `ancestry_prop_*` | No | Optional family of columns for estimated reference ancestry proportions. |

The four INFO columns are one policy: `info_score_threshold` is the requested
floor and `imputation_score_column`/`imputation_score_kind`/
`imputation_score_provenance` are the exact source-column declaration it
requires. Manifest Generation's rules reject a numeric threshold without the
complete triple and a triple without a numeric threshold, on every row; the
pinned shared schema `bundle.check()` runs also checks the rows that will be
built. A declared column is only
meaningful to the GWAS-SSF reader, and the pinned OpenGWASDB validator reads
the reader from the row, not from the Build Recipe's
`source-reader-capability` default. A row with a numeric threshold must
therefore also carry `source_reader_capability` = `opengwasdb.gwas-ssf`. The
Phase B candidate generator writes that column on every row.

For the Phase B GWAS Catalog EUR Hybrid candidate generator, a separate optional
`release_policy.imputation_score_declarations` TSV supplies explicit, independently
sourced per-Analysis score semantics to the **resolver input**. Its exact
headers are `analysis_id`, `imputation_score_column`,
`imputation_score_kind`, `imputation_score_provenance`; kinds are
`imputation_info` or `imputation_r2`. The resolver input also carries the
requested `info_score_threshold`, or literal `NaN` when unmapped. Finalisation
copies the requested floor and the exact triple into the candidate
`analyses.tsv` only for an Analysis whose resolver record carries the post-INFO
state and at least one usable score (see the family
[README](../resources/generators/gwas-catalog-eur-hybrid/README.md) for the
emission rule); every other Analysis emits literal `NaN` and empty triple
cells. A declared Analysis with no usable score is retained: core no longer
reports it as a controlled failure, the registry does not refuse it, and it is
included with literal `NaN` INFO cells. Older bundles may omit all four columns
entirely.

The MAF floor is a `defaults.maf_threshold` release decision applied per
Analysis: an Analysis is exempt (and emits `NaN`) when its Source Metadata
Table row's `genotyping_technology` (`;`-joined, source order) is non-empty and
every technology is in
`release_policy.maf_filter_exempt_genotyping_technologies`; missing technology
metadata is never an exemption. The column is a fact a source's adapter
writes (the GWAS Catalog's from each `-meta.yaml`); the exemption is the
release policy over it (#347). The resolver manifest carries the derived
`maf_threshold` per Analysis and the resolver record's `maf_state` plus its
fingerprint binding decide the emitted candidate value, exactly as for INFO.
Manifest Generation's rules validate the column on every row, independently of
the pinned OpenGWASDB Analysis schema.

A separate optional `store_composition.require_maf_filtered` generator-config
rule decides whether a shared Store may admit an Analysis with no applied MAF
floor. Absent or `false`, every otherwise admissible Analysis is included;
`true` requires a positive `defaults.maf_threshold` and excludes an otherwise
admissible Analysis whose emitted `maf_threshold` is `NaN` as
`not_maf_filtered` (see the exclusions sidecar). The rule runs after every other
membership decision and only at emit, so toggling it needs `--stage emit` and
never a re-resolve. See
[ADR 0033](adr/0033-shared-stores-admit-only-maf-filtered-analyses.md).

A release whose Analyses each measure one molecular target -- proteomics,
such as Sun 2018's SomaScan pQTLs -- adds the target columns `trait_chr`,
`trait_bp`, `mhc`, `target_resolution_method` and `n_target_rows`, rendered
from the Source Metadata Table's target annotation (#300; the retired R
`gwas-ssf-ragged` generator also wrote `n`). A release with no such target (for
example small-molecule metabolomics, issue #26) omits these columns entirely
rather than filling them with placeholder or `NA` values — their absence is how
a reviewer tells the two shapes apart. `tissue` and `context` likewise appear
only in a release that declares them. These columns remain release-specific
with no shared-core equivalent.

The target sidecar, `sidecars/analysis_targets.tsv`, lists each targeted
Analysis's target annotation (assay, gene symbol and Ensembl id, span, MHC
flag, whether the assay is an aggregate, how the target was resolved); it is
evidence, not duplicate Analysis columns. Bundles emitted by the R generator
carry its wider form, with the raw SomaScan and Ensembl fields.

### Accepted build rows

Accepted build rows must have usable sample-size metadata. Analyses with unknown
sample size may appear in Source Inventories, candidate diagnostics, or review
sidecars, but should not be included as buildable rows in an accepted
`analyses.tsv`.

Case/control-style counts follow `sample_size_kind`, not the effect scale: an
Analysis whose tier declares `sample_size_kind = case_control` carries
`n_cases` and `n_controls`, and one whose tier declares any other kind leaves
both blank. ukb-b is why the two are separate -- its provider reports
`units: SD` for binary traits too, so its case-control tier declares
`stored_effect_scale: sd` beside `sample_size_kind: case_control` (#289). Most
Sources pair them (`log_or` with `case_control`), which is why the scale looks
like the deciding field. For time-to-event traits, `n_cases` is the event count
and `n_controls` is the non-event or comparison count reported by the source.
When the counts do not apply both must be blank rather than `0`: zero is a real
count, and writing it where the counts do not apply is exactly the
absence-vs-zero confusion CONTRIBUTING.md rules out. `bundle.check()` rejects a
non-empty count on a non-case-control Analysis (issue #133).

`assigned_ancestry` is one controlled vocabulary on every Analysis, regardless
of `ancestry_assignment_method`: the ancestry-mixture reference's
super-population codes (`AFR`, `AMR`, `EAS`, `EUR`, `MID`, `NAF`, `SAS`) or
empty for unassigned. It is never a free-text Source Ancestry Label
(`European`, `East Asian`, and so on). The tracked translation from the
candidates table's free-text labels to these codes is
`resources/reference-resources/ukb-ancestry-mixture-hg38/source_label_map.tsv`,
read by both the Ancestry Assignment stage and the manifest generators so the
two cannot drift apart. `bundle.check()` rejects any value outside the
vocabulary, so the split cannot silently reappear.

### Blank required values (issue #134)

`bundle.check()` normally fails a row that leaves a required column blank.
Two deliberate exemptions exist, both narrow:

- **Releases Store Release Build will not build.** A release whose status is
  not `accepted`, `built` or `validated` (#247) may leave values blank: a
  `candidate` is still being resolved, and what it must resolve before it
  lands is Manifest Generation's policy, not the contract's (#250). `check()`
  discloses the count as a tolerated gap cited `not buildable`.
- **Legacy monolithic BESD releases.** `OGS-00001` and `OGS-00002` are exempt
  because their required Analytical Metadata is unpopulated in upstream BESD
  sources and cannot be resolved without external study metadata. The exemption
  is scoped to exactly those two named releases. Any new release — including any
  future ragged-BESD or completed release — must provide valid required values
  or fail `bundle.check()`.

This is a known integrity gap, tracked by open issue #134, not an equivalent
alternative to the per-Analysis checksums and source identity enforced for other
formats.

### Legacy `analysis_id` values (issue #319)

`bundle.check()` fails a row whose `analysis_id` is not one path segment, and
names the row. `OGS-00001` and `OGS-00002` are exempt: they carry eQTLGen's
`<probe>::<tissue>` ids (`ENSG00000175445::whole_blood`), which an accepted
bundle may not be edited to remove (ADR 0004), so `check()` discloses the count
as a tolerated gap cited `#319` instead of reporting it as an error. The
exemption is scoped to exactly those two named releases. Every other release —
including any future eQTLGen or other ragged-BESD build, which names its
Analyses by bare probe id and records the tissue in the `tissue` column — must
satisfy the pattern. Retire the guard in favour of
`opengwasdb.model.analyses.validate_analyses()` if OpenGWASDB ever validates the
column (ADR 0017).

## `build.yaml`

The Build Recipe describes *how* the accepted manifest becomes an OpenGWASDB
store. It is the only input to `plan()`, and every value in it is either a
registry fact or an `opengwasdb` flag. It does not record *where* artifacts land
(issue #126).

| Field | Required | Description |
|---|---:|---|
| `store_id` | Yes | Must equal the bundle's `store_id` and its directory name. |
| `layout` | Yes | `dense`, `ragged`, or `hybrid`. |
| `completion_state` | Yes | `observed_only` or `reference_completed`. |
| `build` | Yes for `observed_only`, and for `reference_completed` without `derived_from` | The observed-only build block. A single-id Reference-Completed release builds and publishes its Observed-Only Store with it first (ADR 0037). |
| `complete` | Yes for `reference_completed` | The completion block. |
| `build.command` / `complete.command` | Yes | An `opengwasdb` CLI subcommand; never a Python import path. Supported values are keyed by phase in `plan.COMMANDS`: `build-dense-vcf`, `build-hybrid`, `build-ragged-ssf`, `build-ragged-besd`; `complete-dense`, `complete-hybrid`, `complete-ragged`. |
| `build.options` / `complete.options` | No | `opengwasdb` flag names passed through verbatim. For a 0.4.0 Store, each writer declares one `byte-genome` and one `dbsnp` path. In a same-ID recipe the paths agree across phases. See [CPRA reference inputs](spec/store-release-workflow.md#cpra-reference-inputs). |
| `post` | Yes | Post-processing choices include `top_hits`, `rho`, `clumps`, `overview`, and `validate`. `post.clumps: true` plans `opengwasdb clump` after `rho` and needs `post.ld_stores`, an explicit mapping from Assigned Ancestry to LD Store path (#526). Optional `post.ld_stores_y` and `post.ld_stores_mt` map only ancestries present in `post.ld_stores` (#572). `rho` and `clumps` default off and `validate` defaults on (`plan.POST_DEFAULTS`). `top_hits` and `overview` are always explicit because they vary per release. |
| `indexed_subsets` | No | Optional named Indexed Variant Subset declarations (stores #209, epic #214). A list of `{name, resource_id, variant_list, reference_assembly, checksum?, options?}`. Dense and Hybrid only; a Ragged release rejects any declaration. Every declaration adds one `build-indexed-subset` Step before `overview` and `validate`. See "Indexed Variant Subset declarations". |
| `release_revision` | No | A whole number of 2 or more, for a rebuild that must not claim a served `release_id` (#627). The release's Stores then take `<store_id>-r<N>` and `<store_id>-r<N>-completed` instead of `<store_id>` and `<store_id>-completed`; nothing else changes. `register` refuses a staged Store whose `release_id` the Store has already served and names the next free revision. Absent for a release's first Stores, whose identities are unchanged. |
| `column_map` | When an Analysis reads through `opengwasdb.column-map` | The Column Map binding `{name, sha256, file}` (#292), with no `file` for a built-in map. Required exactly when an `analyses.tsv` row names `opengwasdb.column-map`, or leaves its reader blank under a recipe `source-reader-capability` of `opengwasdb.column-map`. See "Column Map binding". |
| `not_imputed` | Exactly when the bundle carries `sidecars/not_imputed.json` | The not-imputed table binding `{sha256}` (#618): the lower-case hex sha256 of `sidecars/not_imputed.json`, the Analyses a Hybrid completion leaves Observed-Only (`release_policy.not_imputed`). A table without the binding, a binding without the table, or bytes that differ are refused. The completion is given the staged copy as `--not-imputed`. An accepted Increment drop of a named Analysis rebinds it, and the last name's drop removes it; the publication records the change (`published.not_imputed`). See [Not-imputed table](spec/store-release-workflow.md#not-imputed-table). |

A Build Recipe must **not** declare an `artifacts` block: `bundle.check()`
rejects it, because the artifact root is deployment configuration (issue #126).
It must also not declare the superseded family-first layout: the top-level
`store_family_id`, `family_release_id`, and `store_layout` keys, or the nested
`builder`, `source`, `normalisation`, `effects`, and `shape` blocks. Those are
read by no code. Builder inputs that remain real flags go in `options` (for
example `source-reader-capability`, `source-assembly`). Reference Resources,
effect-scale validation, ancestry assignment, and QC-panel configuration are
**Manifest Generator configuration**, not Build Recipe fields; see "Manifest
Generator configuration" below.

```yaml
store_id: OGS-00042
layout: dense
completion_state: observed_only
build:
  command: build-dense-vcf
  options:
    source-reader-capability: opengwasdb.finngen-r13
    source-assembly: hg38
    n-workers: 8
post:
  top_hits: true
  overview: true
```

A Reference-Completed release completes its own Store under its id (ADR 0037).
It declares both blocks and has no `derived_from`: the `build` block builds and
publishes the Observed-Only Store, exactly as the same file would as
`observed_only`, and the `complete` block then completes that published Store
and replaces it. The completion's source is the id's own Store path, so the
recipe names no Store path at all. Dense, Hybrid and Ragged releases are all
planned this way. A Ragged release's `complete` options must name its
`ld-panel` and `ancestry`, which the Observed-View Check is given too.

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
post:
  top_hits: true
  overview: true
```

`post` applies to both phases. `complete-dense` builds the Top-Hit Index
inline, so the completion phase plans no separate `top_hits` step.

Manifest Generation emits that file from the release config's `completion`
block ([release config](spec/release-config.md#completion), #340):

- a reference that is `qualified` and `active` gives one bundle under the
  Store's id, with `completion_state: reference_completed`, the `build` block
  byte-identical to the one the same config emits as `observed_only`, and the
  `complete` block whose `ld-panel` and `ancestry` are its Reference Resource's
  declaration;
- a reference that is `pending`, on hold or `blocked` gives exactly the
  Observed-Only bundle a config with no `completion` block emits, so a bundle
  never declares a completion phase that the config has not qualified and
  activated. `release.yaml`'s notes say the recipe is blocked, and the
  candidate's Validation Record records the reference, with `blocked: true`,
  under `acceptance.completion_reference` (see `validation.yaml` below).

Only an emitted candidate declares this; a Store published before its bundle
declared completion gains the `complete` block through the one amendment an
accepted bundle allows (#305), not through a re-emit.

A two-id Reference-Completed release, from before ADR 0037, is the same file
with a `complete` block instead of `build`. It carries no parent path: the
parent is `release.yaml`'s `derived_from`, and its artifact path is a pure
function of that ID. Existing two-id bundles (OGS-00002, OGS-00022, OGS-00023)
stay valid.

```yaml
store_id: OGS-00043
layout: dense
completion_state: reference_completed
complete:
  command: complete-dense
  options:
    ld-panel: /data/opengwasdb/reference/ld/hgdp1kgp-hg38
    ancestry: EUR
    n-workers: 16
post:
  top_hits: true
  overview: true
```

### Indexed Variant Subset declarations

A Dense or Hybrid Build Recipe may declare optional named Indexed Variant
Subsets (stores #209). Each declaration becomes one `opengwasdb
build-indexed-subset` Step, planned after the Store and its inline top-hit/rho
steps exist and before `overview` and `validate`, so overview reports the subset
and validation audits it. The Step's durable `records/indexed-subset-<name>.json`
is written by the ordinary step executor; no new record schema is introduced.

| Field | Required | Description |
|---|---:|---|
| `name` | Yes | The subset identity. The consumer's grammar `[A-Za-z0-9][A-Za-z0-9._-]{0,127}`, and the registry additionally refuses `..` because the name becomes part of the record filename. Unique within the release. |
| `resource_id` | Yes | `resource_id` of a maintained `kind: variant_list` Reference Resource (`resources/reference-resources/<id>/resource.yaml`). |
| `variant_list` | Yes | The concrete variant list path the build passes as `--variant-list`: canonical ALIDs through format 0.3, normalised CPRAs from 0.4. It must match the resource declaration's `location`. Recorded so the immutable bundle is self-contained; `plan()` never opens it. |
| `reference_assembly` | Yes | The list's assembly, passed as `--reference-assembly`. It must match the resource declaration's `genome_build`. |
| `checksum` | No | The maintained list's sha256 as 64 hex characters. When present it must equal the resource declaration's `checksums.cpra_sha256`. |
| `options` | No | `build-indexed-subset` flags passed through verbatim (`plan.render_options`), so the same declared policy reaches both phases' subset steps. `overwrite` is refused, and so is any key that normalises (`strip().lstrip('-')`) to `variant-list` or `reference-assembly`: those are the declaration's own verified inputs, and re-specifying one in `options` would let the executed CLI use a value the runtime did not hash or check. A value must render as CLI tokens -- a string, number or bool, or a non-empty list of them; a mapping would arrive as its own repr and `null` or an empty list as nothing at all, so both are refused. |

The key is optional; omit it to declare no subsets. An explicit `indexed_subsets:
null` is malformed rather than treated as omitted, so a generator cannot
silently drop a declaration.

```yaml
indexed_subsets:
  - name: hm3
    resource_id: hapmap3-hg38
    variant_list: /data/opengwasdb/reference/hapmap3-hg38/hm3.grch38.cpra.txt
    reference_assembly: GRCh38
    checksum: 16fea6269868f865ef6e610cde9cabdabdc2d8fc03aa354dde4df58b5c2eebba
    options:
      overflow-only: skip
```

That last declaration is OGS-00011's (stores #225). A requested ALID that
only a Hybrid release's shared axis carries cannot be indexed in its Dense
Component, and `--overflow-only skip` leaves such an ALID out and records how
many the subset skipped (opengwas/opengwasdb#324, and that repository's
ADR 0065). The planner does not interpret the flag: it renders the mapping
into the two `build-indexed-subset` steps, build phase and completion phase
alike, exactly as declared.

`bundle.check()` validates the declaration shape (names, required strings,
checksum syntax, uniqueness, Dense/Hybrid only, no `overwrite`, and `options`
values that render as CLI tokens) without any
resource I/O. Whether the `resource_id` resolves, whether the list matches the
maintained checksum, and whether the runtime provides `build-indexed-subset`
are run-time facts the release entry point verifies before a build; the
tracked `opengwasdb` pin provides the capability since stores#218, so the entry
point needs no `PATH` overlay. See
[ADR 0034](adr/0034-indexed-variant-subsets-in-release-planning.md) and the
workflow specification's "Indexed Variant Subsets".

### Column Map binding

A tabular Source Collection read through OpenGWASDB's generic tabular reader
has a **Column Map**: a TOML file declaring which provider column supplies each
field and the collection's conventions (opengwasdb ADR 0063). ADR 0036 has it
travel in the Release Bundle, checksummed, so Analysis Resolution and Store
Release Build read every file the same way (#292).

An Analysis **reads through a Column Map** when its `source_reader_capability`
is `opengwasdb.column-map`. A row that leaves `source_reader_capability` blank,
or has no such column, inherits the Build Recipe's
`build`/`complete` `options.source-reader-capability`. Both values are compared
with surrounding whitespace stripped. A bundle with at least one such Analysis
is **mapped**. A recipe default of `opengwasdb.column-map` does not map a
bundle whose every row names its own reader. A mapped bundle's Build Recipe
binds exactly one map, since files that need different maps belong to different
Source Collections:

```yaml
column_map:
  name: dbgap-phs002453-mvp-gia
  sha256: 3f0c...e9a1   # 64 lower-case hex characters
  file: dbgap-phs002453-mvp-gia.toml
```

| Field | Required | Description |
|---|---:|---|
| `name` | Yes | The map's own `name`, as its TOML declares it. Any non-empty string, as OpenGWASDB accepts. |
| `sha256` | Yes | The sha256 of the map file's bytes, as 64 lower-case hex characters. |
| `file` | Yes, except for a built-in | The file the bundle carries the map in, under `column_maps/`. A file name, not a path: the Indexed Variant Subset grammar `[A-Za-z0-9][A-Za-z0-9._-]{0,127}` with no `..`, ending `.toml`. |

`name` and `sha256` are the fingerprint OpenGWASDB records in a mapped
Resolution Record (`resolution_config.column_map`) and in a mapped Store's
`manifest.json` (`provenance.column_map`). The three can therefore be compared
field for field. `file` is kept apart from `name` so that a map's name never
has to be a safe file name.

**Built-in maps.** OpenGWASDB ships two maps, `gwas-ssf` and `finngen-r13`.
A binding with no `file` names one of them, and the bundle carries nothing for
it, because the pinned OpenGWASDB package holds the bytes. Its `sha256` records
the built-in's checksum as the Resolution Records report it. A binding with no
`file` and any other `name` is refused. A carried copy of a built-in, bound with
a `file`, is an ordinary carried map. A bundle whose rows use the dedicated
readers `opengwasdb.gwas-ssf` or `opengwasdb.finngen-r13` is not mapped and
needs neither a binding nor a file. That covers every bundle registered before
#292.

`bundle.check()` (`_check_column_map`) refuses, reporting every one it finds in
one pass:

- a mapped bundle whose Build Recipe binds no `column_map`;
- a binding in a bundle that is not mapped: a map no Analysis reads through;
- a bound `file` the bundle does not carry at `column_maps/<file>`, or one that
  is a symbolic link or not a regular file;
- a carried map whose bytes do not hash to the bound `sha256`;
- any other entry in `column_maps/`: a carried map that is not bound;
- a `column_maps` that is a symbolic link or not a directory;
- a malformed binding: not a mapping, `null` (omit the key to bind none), an
  unknown key, an empty `name`, a `sha256` that is not 64 lower-case hex
  characters, a `file` outside the grammar, or no `file` with a `name` that is
  not a built-in;
- `column-map` in `build.options`, `complete.options` or a `variant_reference`
  block's `options`. The flag is composed from the checksummed binding, never
  passed through around it.

The contract checks a carried map **shallowly**. It must be UTF-8 TOML with a
`column_map_version` and a `name` equal to the binding's. Its full validation,
covering fields, conventions and refusals, belongs to OpenGWASDB, which applies
it at Analysis Resolution and at every build that reads through the map. The
contract does not copy those rules.

A built-in binding's `sha256` must be that of the map file the pinned
OpenGWASDB ships: `bundle.check()` takes the built-in names, and each file's
checksum, from `opengwasdb.readers.column_map` and refuses any other value,
naming both.

**The checksum contract.** The binding's `name` and `sha256` are one value
everywhere the map is used, and each use is checked against it:

- Manifest Generation passes the resolver `--column-map` (a built-in's name, or
  the release config's `column_map.path`). Every mapped Resolution Record's
  `resolution_config.column_map` must equal the binding, and the map's checksum
  is part of the resolver's settings digest and of the receipt's resolution
  contract, so **a changed map makes its Resolution Records stale**: the
  resolver re-resolves them, and `verify` refuses records made under another
  map. The emitter writes the binding and copies a non-built-in map to
  `column_maps/<file>`.
- Store Release Build passes `--column-map` to every build command that reads
  source files through it: `build-dense-vcf`, `build-hybrid` and the
  `variant-reference` pre-stage. A completion reads a Store and takes none; a
  command that takes no map (`build-ragged-ssf`) is refused for a bundle that
  binds one. A built-in goes by name. A carried map goes as a copy staged at
  `<artifact root>/<store id>/work/column_maps/<file>`, as the derived build
  manifest is, so the planned argv is the same from any checkout.
- Before any build the release entry point, and the Snakefile's `onstart` and
  `column_map` rule, re-hash `column_maps/<file>` against the binding and
  refuse a mismatch, naming the map. The staging rule re-hashes again as it
  copies. Snakemake treats an existing staged copy as up to date, so each step
  that lists it as an input checks the staged bytes against the binding
  immediately before it runs (`resources.verify_staged_column_map`), and a
  retried build whose staged copy changed is refused naming the map.
- `plan()` is a pure function (ADR 0031): it reads only the binding's recorded
  fields. That a built-in's `sha256` is the pinned package's is `check()`'s to
  say.

`assign-ancestry` and `estimate-phenotype-sd` take no map yet (opengwasdb ADR
0063, opengwas/opengwasdb#285).

### The passthrough rule

`options` keys are `opengwasdb` flag names. `plan()` renders `key: value` as
`--key value`, booleans as bare flags (`--key` for true, `--no-key` for false),
and lists by repeating the flag. Validation reuses the writer's worker count
and CPRA reference paths. The engine owns the remaining option schema
(ADR 0023).

An unrecognised or invalid flag fails in the CLI argument parser in
milliseconds, before any expensive work. `plan()` composes only the arguments
that are the registry's own facts — store identity, the declared
`association_coverage` for a Ragged build, the derived build manifest path, and
artifact paths. Everything else comes from `options`.

A flag the registry composes is refused in `options`, because a recipe's copy
would be a second declaration: `plan()` refuses a `build.options` key that
renders `--association-coverage` on a Ragged build, since `release.yaml`
declares that value (ADR 0040) and a recipe change would be a new Store Release
(ADR 0004).

So an engine option needs no registry change to be used. From opengwasdb
v0.6.0, `build-ragged-ssf` lifts an Analysis whose manifest row declares GRCh37
(opengwas/opengwasdb#386): such a recipe states `chain-file: <path>` and, to
move the default of 0.01, `liftover-failure-threshold`, and `plan()` renders
them as it renders any option. The lifted Store records `provenance.lift`, and
the Admission record counts the lift's drops (`lift_unmapped`,
`lift_ambiguous`). Every row of the committed Ragged SSF bundles declares
GRCh38, so none names either option.

### Post-processing support

Post-steps are conditional on `post` and on the selected command's Store-format
support. `plan()` raises rather than planning a step the subcommand cannot
support:

| Step | Supported by | Notes |
|---|---|---|
| `top_hits` | `build-ragged-ssf` plans the standalone `build-ragged-top-hits`. Built inline, so planning no step while the build runs: `build-dense-vcf` (opengwasdb#312, stores#357), `build-hybrid`, `build-ragged-besd`, and every `complete-*`. | Ragged and Hybrid releases often declare `top_hits: false`. To add an index to an existing Dense Store, run `opengwasdb build-dense-top-hits --n-workers N <store>` by hand, as before #357: the release workflow refuses any re-run over a published release, and a forced run rebuilds the Store. |
| `rho` | Dense only (via `complete-dense` or `build-dense-vcf`) | Defaults off. |
| `overview` | Dense and Hybrid (`regenerate-overview`) | Ragged's closed Store envelope excludes `overview.html`, so Ragged releases declare `overview: false`. |
| `validate` | Every release | Defaults on. |

## `validation.yaml`

Release-level acceptance and build validation summary. This table is the one
definition of the format; the workflow specification explains how `register`
produces it rather than restating the fields. A measurement the build did not
report is written as `null` — absence is recorded, never guessed or defaulted
(issue #135).

Two writers produce this file at different times:
- A Manifest Generator writes a candidate bundle's record (Phase B): its
  acceptance checks, sidecar `reports` and `warnings`.
- `register` writes the record of a built release (issue #119).

`register` replaces the candidate's record; it does not merge with it. Its
`status`, `checks`, `warnings` and `errors` hold only that run's findings: the
`opengwasdb validate --format json` verdict as `checks.store`, with that run's
`warnings` and `errors` exactly as validate printed them. None of them carries
anything from the record being replaced (#195).

The candidate's Phase B acceptance evidence is kept in its own labelled
`acceptance` block, apart from those findings, and nothing in it feeds them
(#195). `register` fills the block in one of three ways:
- **From a candidate record** (one whose `validator.name` is not
  `opengwasdb validate`): every block it holds, verbatim -- its `checks`,
  `warnings` and `reports`, and whatever evidence its generator records, such
  as `reference_overlap` (OGS-00011), `store_composition` (#203) or a dbGaP
  candidate's own `acceptance` -- except the fields that describe the
  generator's run rather than the bundle: `status`, `validated_at`,
  `validator`, `build_environment`, `observed` and `errors`. The block is dated
  by the candidate's own `validated_at` and tied to the commit that record came
  from. A candidate block named `recorded_at` or `commit` is refused, since it
  would overwrite that dating.
- **From a `register`-written record:** its `acceptance` block is passed on
  verbatim, because the accepted bundle it describes is immutable.
- **Not at all, from a record #135 migrated** (OGS-00001..7). Those records
  mix Phase B evidence with an earlier build's findings, so nothing is
  extracted from them; git keeps them.

`register` names no generator's evidence, so a generator that records a new
kind is carried without changing `register` (#250).

A `built` or `validated` release must carry a `validation.yaml` whose `status`
is one of `not_run`, `passed`, `passed_with_warnings`, or `failed`;
`bundle.check()` rejects any other value. A `validated` release needs `passed`
or `passed_with_warnings`: a passing `opengwasdb validate` is what makes a
release validated, and its warnings are kept in the record (#195; see the
workflow specification's "The Release Status a Validation Record gives"). A `candidate`, `accepted`,
`superseded`, or `withdrawn` release needs none.

| Field | Required | Description |
|---|---:|---|
| `status` | Yes | `not_run`, `passed`, `failed`, or `passed_with_warnings`. The release-level verdict. |
| `validated_at` | No | Timestamp of the latest validation run. |
| `validator.name` | No | The validator that produced the verdict. `register` writes `opengwasdb validate`; a deleted generator adapter is never named (issue #135). |
| `validator.version` | No | Validator version, git commit, or script hash. `register` writes `opengwasdb@<commit>` of the engine that ran `validate`, from its step record (#410). |
| `build_environment.opengwasdb_version` | No | `opengwasdb` package version the record was produced against. `register` writes the version of the engine that wrote the Store, from the Store-producing step's record (#253). |
| `build_environment.opengwasdb_commit` | No | `opengwasdb` revision the record was produced against. `register` writes the commit of the engine that wrote the Store, from the Store-producing step's record (#253); before #253 it was the `opengwasdb` on `PATH` when `register` ran. |
| `build_environment.python_version` | No | Python version of the registering environment. |
| `build_environment.platform` | No | Platform string of the registering environment. |
| `build_environment.engines` | No | Every engine the phase's step records name, in plan order, each with `opengwasdb_commit`, `opengwasdb_version` and the `steps` it ran (#410). One entry for a phase run under one engine; more when a step was re-run or added under a newer engine of the same Store format. A record naming no engine is listed under `unavailable`. `register` writes it from #410 on; records written before it do not carry it and are not migrated. OGS-00011's names one engine although its step records name three. |
| `observed.format_version` | Yes | OpenGWASDB store format version of the published Store, or `null` when none could be read. A step's report (the producing step's stdout JSON) wins; when no step reported one, `register` reads it from `opengwasdb info --format json` on the Store, through `ogstores.store_info.store_info` (lifted out of readiness), the registry's one reader (ADR 0023, #512). When that command fails, the field stays `null` and the reason is kept in the register record (`records/register.json`, key `format_version_unread`); `register` never assumes a value. `backfill-observed` fills it in records registered before #512 from the same command, and fills only a `null`: where a value is recorded and `info` disagrees, it refuses the Store. Run on 25 Nov 2026, it recorded 0.2.0, 0.2.1 and 0.2.2 for the 18 built Stores on disk; OGS-00022 and OGS-00023 (Store missing from the Artifact Root) and the unbuilt ones stay `null`. History: until #195 it defaulted to `"1.0"`, so OGS-00001..3 once recorded `"1.0"` for Stores whose manifests said `0.1.0`; they have since been rebuilt and record their Stores' own versions. From `0.2.3` (opengwasdb#338, ADR 0068) the Store's `analyses.tsv` also carries `n_missing_se_out_of_range` and the Store holds no SE above 65,504; `register` copies the format and neither the column nor its counts. |
| `observed.n_analyses` | Yes | Analysis count the build reported, or `null` when it was not recorded. |
| `observed.n_variants` | Yes | Variant count the build reported, or `null` when it was not recorded. Only a producing step that prints the count fills it, so a build that prints none (OGS-00011's) records `null`; opengwas/opengwasdb#488's `opengwasdb info --json` makes it complete, at registration and in the backfill below. A same-ID correction (`publish-correction`) has no producing step: its record gives the length of the release's own variant axis, from the header of its position sidecar `variant_position.npy` (`ogstores.release_facts`, #643), and `null` for a release without one. Never the engine's `provenance.n_variants`, which a completed Dense release carries from before its completion: OGS-00009's corrected record said 9,846,080 for an axis of 20,931,948 until `backfill-observed --release-facts` measured it. |
| `observed.n_associations` | Yes | The association count the producing step (`build` or `complete`) reported, or `null` when it was not recorded. It is the Store's observed association count, never a value `register` derives: until #322 a Dense build that reported none recorded `n_variants × n_analyses`, which counts matrix cells and overstates a Store with empty cells. A release published from an Increment records the splice's count of stored cells, imputed ones included (ADR 0045). opengwas/opengwasdb#488's `opengwasdb info --json` makes it complete. |
| `observed.association_coverage` | No | The Association Coverage the producing step reported, or `null` when it did not: evidence about the build, not the fact the Analysis Catalog serves, which is `release.yaml:association_coverage` (issue #341). The value is what opengwasdb reports, in the same four-value vocabulary as this repository (`gwas`, `cis`, `cis_and_signals`, `signals_only`); a legacy `full` in a Store built before opengwas/opengwasdb#298 reads as `gwas`. `register` records it as reported, checks no vocabulary of its own, and refuses a report that differs from the release's declaration, naming both values (#341): the builder was given the declared value, so a Store at another coverage is not the Store the bundle describes. Read from the step's stdout JSON, never from the Store's `manifest.json` (ADR 0023, #322). A present value that is not a non-empty string is refused, not recorded as `null`. `register` writes the key on every publication from #322 on; records written before it do not carry it and are not migrated. |
| `observed.reference_assembly` | No | The reference assembly the producing step reported, or `null` when it did not, such as `GRCh37` or `GRCh38`. Read from the step's stdout JSON, never from the Store's `manifest.json` (ADR 0023, #322). A present value that is not a non-empty string is refused, not recorded as `null`. `register` writes the key on every publication from #322 on; records written before it do not carry it and are not migrated. |
| `observed.store_bytes` | Yes | The published Store's size on disk in bytes: the sum of `st_size` over every file under its directory, measured by `register` at publication from a stat of each file (`ogstores.store_size.store_size_on_disk`, the one definition of a Store's size on disk; #502). A stat opens no Store file, so it is no Store read under [ADR 0023](adr/0023-the-registry-store-seam-is-a-command-line.md). `null` when no Store was on disk to measure, and in records written before #502 until the backfill below fills them. |
| `observed.has_hm3` | No | `true` when the Build Recipe declares the HM3 Indexed Variant Subset (`indexed_subsets` entry named `hm3`) and the publishing phase's step that builds it (`indexed-subset-hm3`, or `completion-indexed-subset-hm3`) succeeded; `false` when the recipe declares none, so the phase plans no such step, or the step's record shows it failed; `null` when the phase plans it and no record says how it ended. Read from the recipe and the step records, never from the Store (#502). |
| `observed.has_rho` | No | Whether the Build Recipe built a Dense Rho Matrix: `true` when the recipe runs the `rho` step (`post.rho: true`, which plans `build-dense-rho`) and it succeeded; `false` when that step's record shows it failed; `null` otherwise. A recipe that runs no `rho` step says nothing about a Rho Matrix built by hand outside it, as OGS-00022's and OGS-00023's were, so such a Store is `null`, never `false`; a hand-built Rho Matrix is not recorded. `null` too when the phase plans the step and no record says how it ended. Read from the recipe and the step records, never from the Store (#502). |
| `observed.has_clumps` | No | Whether the Build Recipe clumped the Store's 5e-8 tier: `true` when the publishing phase plans the `clump` step (`post.clumps: true`) and it succeeded; `false` when that step's record shows it failed; `null` when the recipe plans none (a Store clumped by hand outside it is not recorded) or no record says how it ended. Read from the recipe and the step records, never from the Store (#526). A same-ID correction's record, which no phase's steps produced, measures `has_hm3`, `has_rho` and `has_clumps` on the published release instead, by `stat` alone: whether its `data.zarr` (a Hybrid's `dense/data.zarr`) holds `indexed_subsets/hm3`, `rho` and `top_hits/*/clumps` (`ogstores.release_facts`, #643). There a missing one is `false`. |
| `observed.n_loci_5e8` | No | The number of 5e-8 loci, as `opengwasdb clump` printed it in its stdout JSON; `null` unless the step ran, printed none, or clumped nothing (every Analysis lacked an LD Store). Never computed by `register` (#526). A same-ID correction's record gives the total `clump` wrote into the release's own `analyses.tsv`, over the Analyses that hold a count, as the engine totals it: `null` when none does or the release holds no Clumps (`ogstores.release_facts`, #643). |
| `observed.n_unclumped_5e8` | No | The 5e-8 rows the engine could not clump, as `opengwasdb clump` printed them; `null` as `n_loci_5e8` is (#526). |
| `observed.n_top_hits` | No | The Store's top-hit counts, a mapping from threshold to count, or `null`. `null` when `post.top_hits` is false, because the Store has no Top-Hit Index. No step prints the counts today, so every record carries `null` until opengwas/opengwasdb#488's `opengwasdb info --json` reports them; register and the backfill then fill it (#502). |
| `observed.build_elapsed_s` | Yes | Summed step elapsed seconds, or `null` when it was not recorded. For a release that completes its own Store it is the steps of both phases that ran (ADR 0037); a step the recipe gained after the build published (a `post.*` step, ADR 0044) has no build record and adds nothing (#532). |
| `observed.validate_status` | Yes | The validate verdict the release-level `status` is derived from. |
| `observed.release_id` | No | The `release_id` of the Store this publication published, as `opengwasdb info` reports it (#627). `register` records it only once `info` agrees with the plan and the record's one `--release-id`; a rewrite records the id `info` reports for the staged release, and an in-place addition (ADR 0044) the published Store's, which its staged copy must report. Absent in records written before #627: `ogstores.bundle.record_release_ids` then reads `rewrite.release_id`, the last Increment's and the last addition's `release_id` first, and implies it from `observed.completion_state` only when none is recorded: `<id>-completed` for a completed release that completes its own Store, `<id>` otherwise. |
| `observed.completion_state` | No | The completion state of the Store this publication published (#307, [ADR 0037](adr/0037-reference-completion-replaces-its-store.md)): `observed_only` for a build phase, which for a release that completes its own Store is the Observed-Only Store users can query while completion runs, and `reference_completed` for a completion phase or a two-id child. It follows the phase published, never `build.yaml`'s declaration, and is read from the plan and the bundle rather than from the Store (ADR 0023). A rewrite's publication (`publish-rewrite`, ADR 0043) has no plan phase of its own, so it records the state `opengwasdb info` reports for the staged release, through the same command-line seam that reports its format, and `backfill-observed` fills a missing one the same way (#525). Absent in records written before #307; the master list then reports the bundle's declared state, which for an Observed-Only Store and for a two-id child is the state that record's Store was published in. |
| `observed.variant_reference` | No | Variant-reference provenance (issue #148): `provided` when the artifact already existed (a skipped `variant-reference` pre-stage, or a build option naming an existing panel with no declared pre-stage, as OGS-00004/OGS-00005 do), `extracted` when the workflow ran `extract-variant-reference`, and absent when the release uses no variant reference. Acquisition provenance only: neither value proves orientation or replaces the engine Variant Reference marker v1 declaration (stores #472). |
| `observed.rsid_conflicts` | No | What a Hybrid build's rsid harvest compared across its sources (issue #225, opengwas/opengwasdb#306): `policy`, the `on-rsid-conflict` policy it built under (`refuse` or `drop`); `n_keys`, how many routing keys its sources named differently; and `n_variants`, how many stored variants that left with no rsid under `drop`. The counts are `0` when the harvest disputed nothing and `null` when it compared no names across sources, so absence is never recorded as zero. From opengwasdb v0.6.0 only a reference that named its own rsids gave `null`, and since opengwas/opengwasdb#258 none does: every single-pass build runs the harvest, so `null` is on a record written before #258 only (the counts a build reports under a named reference are the harvest's, `0` when it disputed nothing). A `--reference-panel` build harvests names too, reports counts and accepts `drop` (opengwas/opengwasdb#379); a record written before then by such a build keeps its `null`s. A release that completes its own Store carries them from its build phase, whose builder reports them and whose `complete-hybrid` reports none (issue #225, [ADR 0037](adr/0037-reference-completion-replaces-its-store.md)). Absent when no build record carries the block, as one from a runtime without the policy does. The build's `sample` of disputed keys is not a measurement and stays in its step record (`records/build.json`). |
| `checks.store` | Yes, `register` record | This run's `opengwasdb validate --format json` verdict: `failed` when `ok` is false, `passed_with_warnings` when it reported a warning, `passed` otherwise, and `not_run` when the plan has no validate step. The only check a `register`-written record carries (#195). |
| `checks.schema` | Yes, Phase B record | Whether required files and fields conform to OpenGWASDB's shared core schema and this registry's release-bundle requirements. Written by a Manifest Generator; not carried into a registered record. |
| `checks.files` | Yes, Phase B record | Whether referenced source or filtered files exist and match checksums. Written by a Manifest Generator; not carried into a registered record. |
| `checks.reader_smoke_test` | No | Whether OpenGWASDB can read a small sample from each source file or bundle. |
| `checks.ancestry` | No | `not_run` when the release has not opted into `ancestry_assignment` (or opted in but every Analysis was skipped for lacking usable source AF). Otherwise reflects the AF-based ancestry sidecar evidence: `passed` when every attempted Analysis cleared its gates with no source/assigned mismatch, `passed_with_warnings` when at least one attempted Analysis failed a gate or disagreed with its source-declared ancestry, and never a bare `passed` implying validation ran when it did not. |
| `checks.effect_scale` | No | `not_run` when the release has not opted into `effect_scale_validation`, or when it has opted in but reflects only controlled-vocabulary validity. Once a release opts in, this must reflect the empirical reference-AF/source-AF SD-estimation sidecar outcome across attempted Analyses (`passed`, `passed_with_warnings`, or `failed`), not merely that declared vocabulary values are valid. |
| `checks.sd_estimation` | No | `not_run` when SD-estimation was not attempted. Otherwise `passed` only when the sidecar is internally consistent (every attempted, warned, or failed Analysis has a matching sidecar row with required fields populated) and no attempted Analysis has status `failed`; `passed_with_warnings` when at least one Analysis has status `warning`, or `skipped` for a reason that should be reviewed (for example `no_reference_resource_for_ancestry`); `failed` otherwise. |
| `checks.sparse_regions` | No | Whether ragged region sidecars match filtered files. |
| `store_composition` | No | The candidate's Store composition rule evidence (Phase B record, #203; [ADR 0033](adr/0033-shared-stores-admit-only-maf-filtered-analyses.md)). |
| `store_composition.require_maf_filtered` | No | Whether the rule ran: `true` when the generator config set `store_composition.require_maf_filtered`, `false` otherwise. |
| `store_composition.maf_floor` | No | The configured `defaults.maf_threshold` as a string, or `null` when none was configured. |
| `store_composition.unfiltered_included` | No | Number of included Analyses with no applied MAF floor. |
| `store_composition.unfiltered_included_off_reference_rows` | No | Sum of those Analyses' build-eligible rows off the variant reference, or `null` when no `variant-reference` is declared or any counted Analysis lacks the resolver count. |
| `store_composition.unfiltered_routed` | No | Number of Analyses excluded as `not_maf_filtered`. |
| `store_composition.unfiltered_routed_off_reference_rows` | No | The same off-reference sum for the routed Analyses, or `null` under the same absence rule. |
| `trait_ontology_mapping` | No | The Trait Ontology Mapping step's evidence (Manifest Generation record, #286). |
| `trait_ontology_mapping.canonical_trait_mapping_table` | No | The Canonical Trait Mapping Table the run read: `resource_id`, `version` (from its `resource.yaml`), `location`, `sha256` of the table file, and `rows`. |
| `trait_ontology_mapping.method_counts` | No | Analyses per `trait_ontology_mapping_method`: `source_provided`, `canonical_table_lookup`, `unmapped`. |
| `trait_ontology_mapping.source_id_without_label` | No | How many `source_provided` mappings carry a source term with no label. They are kept; the count is for review. |
| `trait_ontology_mapping.rejected_source_terms` | No | Each source term the #141 guards rejected: `analysis_id`, `source_trait_ontology_id`, `source_trait_ontology_label` and `reason`. Empty when none was rejected. |
| `quality_checks` | No | The candidate's Quality Check summary (Manifest Generation record, #285; [ADR 0036](adr/0036-manifest-generation-is-one-pipeline-fed-by-source-connectors.md)): one entry per check, keyed by its name. Per-Analysis results are in the [Quality Check sidecar](#quality-check-sidecar). |
| `quality_checks.<check>.kind` | No | `exclusion` or `warning`, as the check declares it. |
| `quality_checks.<check>.stage` | No | The precedence slot where a failed exclusion takes effect: `resolved`, `ancestry_read`, `selection` or `target_ancestry` (see the sidecar). |
| `quality_checks.<check>.measures` | No | What the check reads, in words; it names a reviewed listing where OpenGWASDB does not measure the value yet. |
| `quality_checks.<check>.threshold` | No | The threshold this release applied, or `null` for a check that tests a status. |
| `quality_checks.<check>.default_threshold` | No | The shared default, or `null`. |
| `quality_checks.<check>.overridden` | No | `true` when the generator config's `quality_checks` block overrode the default. |
| `quality_checks.<check>.results` | No | How many Analyses had each result: `passed`, `failed`, `not_applicable`, `unmeasured`, `invalid`, `warning`. |
| `quality_checks.<check>.excluded` | No | For an exclusion: how many Analyses it excluded. An Analysis that failed it after an earlier rule excluded it is counted under `results.failed` only. |
| `quality_checks.<check>.warned` | No | For a warning: how many included Analyses failed it. Each warning check that warned also adds one line to `warnings`. For an exclusion that may warn (`assigned_ancestry`, #287): how many included Analyses had a `warning` result. |
| `reports` | No | URIs or paths to detailed reports. A Phase B record points at its sidecars; `register` writes no top-level `reports` (#195). |
| `warnings` | No | List of non-blocking warnings. In a `register`-written record, exactly the `warnings` list `opengwasdb validate --format json` printed for this run. Reference-AF effect-scale warnings should name the Analysis and reason, for example low reference-AF overlap, an allele mismatch, unstable implied SD, a missing reference resource for the assigned ancestry, or scale inconsistency versus the declared effect scale. |
| `errors` | No | List of blocking errors. In a `register`-written record, exactly the `errors` list `opengwasdb validate --format json` printed for this run. |
| `replaced.archive` | No | Written when this run replaced a published release (`--config force=1`, #195): the `replaced/<UTC>/` directory beside the Store. It holds the replaced `store.opengwasdb`, its `records/` and a copy of its `validation.yaml`, and nothing deletes it. Also written when a completion phase replaced its own Observed-Only Store (ADR 0037): that Store is deleted, and the archive holds copies of its `records/register.json`, of the passing `records/completion-observed-view-check.json` and of its `validation.yaml` (#309). |
| `replaced.replaced_at` | No | When this run replaced it. |
| `recompletion` | No | Written when the published release was completed again from its predecessor's observed associations by `pixi run recomplete` ([ADR 0037](adr/0037-reference-completion-replaces-its-store.md), amendment for stores#665). The completion phase's register record holds it too. |
| `recompletion.source_release_id` | Yes, in the block | The replaced completed release, whose observed associations the new one holds. |
| `recompletion.observed_release_id` | Yes, in the block | The `release_id` the extracted Observed-Only release took: the build phase's id under the recipe's `release_revision`. It was never published. |
| `recompletion.build_release_id` | Yes, in the block | The `--release-id` the build from source ran with, as `records/build.json` records it. `amendment.published_store_changes` accepts the plan naming `observed_release_id` in its place, and nothing else. |
| `recompletion.rebuilt_from_source` | No | `true` when the observed data was built again from the study files (`--from-source`) rather than extracted. `build_release_id` is then `observed_release_id`. The record keeps the replaced one's `effect_scale_corrections`, and gains the entry in the bundle's `corrections/built-in.json`, if any. |
| `recompletion.rebuilt_releases` | No | For each release built again from source with Increments published, how many: `{release_id: count}`. All of them are in its rows. It places a later effect-scale correction of that release (`increment.correction_placements`), and is carried forward. |
| `rewrite` | No | Written when the published release is one `opengwasdb rewrite-release` derived from the release it replaced, published by `pixi run publish-rewrite` (#533, [ADR 0043](adr/0043-a-rewritten-release-is-published-through-the-registry.md)). Such a record carries `observed` from the replaced record, except `format_version`, `store_bytes` and `validate_status`, which are measured again, `build_elapsed_s`, which adds the rewrite's and the re-validation's time, and, for a conversion, `n_associations` and `n_top_hits`, which are `null` (the workflow specification's `validation.yaml` section says why). The same block is in the register record. |
| `rewrite.record` | Yes, in the block | The step record of the rewrite, `records/rewrite-release.json`: the command, its engine, start, end, exit, peak RSS and log, from the operator's evidence. |
| `rewrite.staged` | Yes, in the block | The path the rewrite staged the release at, before it was published. |
| `rewrite.command` | Yes, in the block | The rewrite's argv, as the evidence records it. |
| `rewrite.convert_legacy` | Yes, in the block | `true` for a `--convert-legacy` conversion of a 0.2.0-0.2.2 Dense release (opengwas/opengwasdb#492), `false` for a 0.2.3 rewrite. |
| `rewrite.release_id`, `rewrite.format_version` | Yes, in the block | The published release's, as `opengwasdb info --format json` reports them. |
| `rewrite.source_release_id`, `rewrite.source_format_version` | Yes, in the block | The replaced release's, as `opengwasdb info --format json` reported them before it was replaced. |
| `rewrite.deviations` | Yes, in the block | The deviations the conversion records that `validate` reported, as rule names: the rules of its warnings. Empty for a 0.2.3 rewrite, which records none. A rebuild from source clears them. |
| `rewrite.carried_warnings` | Yes, in the block | The messages of warnings the replaced Validation Record carried unchanged and the staged release still reports, apart from the deviations. Empty when it carried none. |
| `correction` | No | Written when the published release is a same-ID correction published by `pixi run publish-correction` (#626, ADR 0045's amendment; ADR 0046 §10). The same block is in the completion register record. It carries the acceptance by value, the review's summary, `producer: correction`, the step record, the staged path, the published and replaced `release_id`s, the carried warnings, the deviations and the sha256 of the two derived `work/` files. The rows below are the keys an effect-scale correction adds. |
| `correction.outcome` | Effect-scale only | `effect_scale_corrected`. |
| `correction.table` | Effect-scale only | The reviewed table `opengwasdb rescale-effects` read, kept in the bundle, as `{path, sha256}`; the acceptance binds the same sha256. |
| `correction.rescaled` | Effect-scale only | Each rescaled Analysis, in physical order: `analysis_id`, `basis`, `factor` and its scale columns `from` and `to`, as the engine recorded them in `provenance.effect_rescale`. |
| `correction.read_back` | Effect-scale only | What the read-back compared: the acceptance's `windows`, the compared cells of rescaled Analyses by stored copy of the SE (`copies`: the Dense plane, the Overflow, the 5e-8 Top-Hit tiers, each Indexed Variant Subset), `rescaled_cells`, `unchanged_cells`, the tolerance `rtol`, `held_none`, the copies that hold no data of a rescaled Analysis and so were not required, `tier_rows_copying_their_association` (tier rows held to the associations they copy, at 1e-6 relative), and `notes`. |
| `correction.validation` | Effect-scale only | Why no `validate` ran: the engine proved what it wrote and the registry checked the inventory, the rows and the record and read a sample back (owner, 12 Dec 2026). `status` and `warnings` are the replaced record's. |
| `correction.bundle_analyses_sha256` | Effect-scale only | The bundle's `analyses.tsv` sha256 `before` and `after` its rescaled rows were corrected. |
| `correction.unsettled` | Effect-scale only | Analyses whose scale the review left unsettled, named in the erratum, unchanged. The acceptance states it, empty or not. |
| `correction.unrecorded_exclusions` | No | The reviewed opt-outs of per-variant N the release holds without recording them, each `{analysis_id, sample_size, reason}`. A correction carries the replaced record's through and checks each again. |
| `correction.after_increments` | Effect-scale only | How many entries `increments` held when it published. While it still holds that many, the correction is the latest publisher of the derived `work/` files. |
| `effect_scale_corrections` | No | Every effect-scale correction the Store's releases carry, oldest first, each `{release_id, replaced_release_id, table: {path, sha256}, rescaled, erratum, unsettled}`. Also in the completion register record, and carried by every later publication. A later Increment's row of a rescaled Analysis is read with the corrected scale columns it records, and a forced rebuild is refused while it is present. |
| `acceptance` | No | The accepted bundle's Phase B acceptance evidence, kept apart from this run's findings (#195). See above for when `register` writes it. Absent when there is none to keep. |
| `acceptance.recorded_at` | Yes, in the block | The candidate record's own `validated_at`. |
| `acceptance.commit` | Yes, in the block | The commit the candidate record came from, or `null` when the file was untracked or modified since its last commit, so no commit describes it. |
| `acceptance.<block>` | No | Every other block of the candidate record, verbatim, except `status`, `validated_at`, `validator`, `build_environment`, `observed` and `errors`: its `checks`, `warnings` and `reports`, and any evidence its generator records. A block the candidate did not have is absent. |

**Recording observations into a published bundle (#502).** An accepted Release
Bundle may change in exactly two ways, and neither changes its membership: an
Observed-Only bundle may gain a completion block ([ADR 0037](adr/0037-reference-completion-replaces-its-store.md)),
and observations about its built Store may be recorded into its Validation
Record's `observed` block. The Store facts `store_bytes`, `has_hm3`, `has_rho`
and `n_top_hits` describe the Store as it is served, and a record written before
`register` measured them lacks them. `pixi run -e dev backfill-observed`
(`ogstores.backfill_observed`) writes them into the Validation Record of every
`built` or `validated` bundle, by the same rules `register` uses, reading the
Artifact Root without writing to it. It edits those four keys and nothing
else, and is idempotent; `--dry-run` prints what it would change. It refuses a
record that holds a key twice, whose Store-fact line carries a comment the
edit would drop, or whose edit would change any other key. It skips a record
with no `observed` block, and it reports by name, as its own outcome, a bundle
whose Store is missing from the Artifact Root and leaves that bundle as it is.
After the backfill no `built` or `validated` bundle whose Store is on disk
carries a `null` `store_bytes`; `has_rho` and `n_top_hits` keep the `null`s
defined above. It runs once, after opengwas/opengwasdb-stores#498 rewrites
every Store to format 0.3.0, and again for the counts once
opengwas/opengwasdb#488 reports them.

`backfill-observed --release-facts <id>...` (#643) writes the facts a same-ID
correction's record measures on its release (`n_variants`, `has_hm3`,
`has_rho`, `has_clumps`, `n_loci_5e8`, `n_unclumped_5e8`;
`ogstores.release_facts`) into the records of the named Stores, for a
correction published before `publish-correction` measured them. It refuses a
record that names no `observed.release_id`, and one whose Store serves another
release by `opengwasdb info`. It replaces what the record holds, `n_variants`
included, and leaves a fact the release's tree cannot say as recorded; the edit
and its checks are the ones above. Run on 27 Dec 2026 for OGS-00009 and
OGS-00011.

The record's top-level `status` is the release-level verdict, and the generated
master list publishes that value and no other. A per-check entry in `checks`
describes one check and cannot override the record: a record reads
`status: failed` precisely when a check failed, and publishing the passing check
in its place is the "wrong answer that looks like a right answer" CONTRIBUTING
names as the worst outcome.

**An effect-scale correction's rows (#643, ADR 0046 §10).** A published bundle's
`analyses.tsv` also changes when `pixi run publish-correction` publishes an
effect-scale correction. For each Analysis the engine rescaled, the scale
columns the bundle carries (`stored_effect_scale`, `original_effect_scale`,
`original_sd`, `original_sd_method`, `sample_size_kind`, `n_cases`,
`n_controls`) take the corrected values from the engine's record; every other
cell and the header stay as they were. `original_sd_dispersion`, which the
engine writes into the Store, is not a bundle column, and it is compared only
where both tables hold it. The reviewed table the engine read is kept at
`corrections/<name>.tsv`, with the engine's columns `analysis_id basis
stored_effect_scale n_cases n_controls source reason`, and the acceptance
binds it by sha256. `sidecars/sd_estimation.tsv` is left as the build
recorded it: it says how each SD was estimated, and no reader takes a scale
from it. The effect labels a correction sets (`effect_unit`, `effect_type`,
`effect_exposure`, `effect_exposure_unit`, `effect_derivation`, ADR 0047) are
the Store's and the Validation Record's: a correction adds no column to the
bundle, and a rebuild is refused until the bundle carries each one set. The rows are written only after the corrected Store is in place
(`register.complete_publication`, from the marker's `correction_work`), so a
run stopped earlier leaves the bundle describing the release that serves.

## Increment Bundles

A validated Reference-Completed Hybrid, or Dense Store of format 0.4.0, that completes its own Store may change
its membership under the same Store id, as a new Store Release, through an
**Increment Bundle** ([ADR 0045](adr/0045-increment-bundles-add-and-remove-analyses-under-one-store-id.md)).
Each one is a directory `increments/<nnnn>/`, numbered from `0001` with no gaps:

```text
stores/OGS-00011/increments/0001/
  increment.yaml       the declaration, the owner's acceptance, the publication
  analyses.tsv         the rows it adds, in the bundle's columns and order (absent when it only drops)
  sidecars/*.tsv       their evidence, each with the bundle's sidecar header
  superseded/          the bundle's rows its replacements and re-admissions take the place of
    analyses.tsv         byte for byte as the bundle held them, with its header
    sidecars/*.tsv       their sidecar rows, likewise (only sidecars that held one)
  source-record.json   the owner-attested facts the published release did not record
```

An increment touches no other bundle file until the increment route publishes
it and folds it in (#560): its rows are appended to `analyses.tsv` (with
`analysis_index` continuing) and to each sidecar it carries, and each drop's row
becomes `exclude_from_build: true` with `inclusion_reason`
`excluded: removed_in_increment_<nnnn>: <reason>`. `quality_checks.tsv` sets the
drop's exclusion columns to `true` and `removed_in_increment_<nnnn>`, and
`exclusions.tsv` gains its row. A replaced or re-admitted Analysis's bundle row,
and its rows in every sidecar, are taken out and its increment rows put in their
place, after the kept rows in the increment's order, with `analysis_index`
renumbered: one row per id, and a re-admitted row's exclusion reason never left
beside it. Its old rows stay in the increment's `superseded/`. The not-imputed
table keeps a replaced Analysis's entry, since it is still built, and a
re-admitted one never had one. `source_readiness.tsv` is inventory-scoped and
stays in the increment's directory, unfolded. `ogstores.increment.fold` is that
fold, and is pure. Manifest Generation writes an increment, never over one past
`candidate`:

- `python3 -m manifest_generation.generate_candidate <id> --config <the bundle's own release config> --increment --reason … --selection <roster.tsv> [--require-added ID]`
  resolves and renders exactly the roster's Analyses (an `analysis_id` or
  `accession` column; each a ready inventory row the bundle has never held,
  unless `--replacements <table>` or `--readmissions <table>` declares it, with
  `--erratum-issue` and `--erratum-text` or `--erratum-text-file` for replacements). A table has one row per
  id (`analysis_id, fault, issue, repaired[, filter_evidence, maf_threshold,
  info_score_threshold]`, `repaired` naming build inputs separated by commas,
  and a floor column the reviewed floor the replacement moves to, with
  `filter_evidence` its reason and `repaired` then possibly blank, or
  `analysis_id, changed, evidence[, never_admitted]`), and rows that share every field become one
  entry (`emit.read_declarations`). The emit writes the bundle's superseded rows
  into `superseded/`, and lets a re-admitted row keep its own bundle row's
  `checksum`;
- a Shared Hybrid's (ADR 0046 §1, §2) adds `--collection-config <config>` once for each other
  Source Collection it takes Analyses from. Each config declares `shared_hybrid: true` and
  shares every setting of the bundle's own but its Source Collection, defaults and reviewed
  per-Analysis tables (`candidate_workflow.shared_policy`; the Column Map is shared, as the
  build reads every row through the parent's): a difference is refused, naming the setting.
  The bundle's `release.yaml` must declare `shared_hybrid` with the configs' ancestry and
  `policy_digest`, the digest of the shared policy (`generate-candidate --print-shared-declaration`
  prints both for a config). A config whose shared policy has another digest is refused before
  anything resolves, so every admission rule the generator has is pinned, not only those the
  receipt contract records. Ids
  whose files share a checksum are refused and sent to alias review, as the emit refuses
  two increment rows with one checksum. Each collection the roster takes rows from records its
  redistribution terms, and in a public Store only `permitted` enters (§6). Each roster id
  comes from the one frozen inventory that holds it; an id two hold is refused;
- `python3 -m manifest_generation.emit <id> --increment --from <dir> --selection <roster.tsv>`
  emits one rendered elsewhere, reconciled to the roster. A rendered `increment.yaml` with a
  `corrections` key refuses, and nothing is written (#626);
- `python3 -m manifest_generation.emit <id> --increment --drop ID=REASON --reason …`
  writes a drop-only one.

Every route that adds rows passes one check (`manifest_generation.resolution_agreement`),
which `generation_rules.check_with_contract` runs on each open Increment: the emit, from
generation or `--from`, holds the Increment it stages to it, and `bundle-check` a finished one.
It reads the Store's receipt (`release.yaml` `source_snapshot.resolver_receipt`) and each
receipt the Increment names, each only where its bytes are the recorded sha256, else the copy
kept by content in a Resolution Area's `evidence/`. Each receipt's settings are read back from
its own argv and contract and must give the digest it stored, by its own formula. Then each
must agree with the Store's: the same settings and files; the same admission settings in the
contract (`PINNED_CONTRACT_KEYS`); for a Shared Hybrid, the `shared_policy_digest` the Store
pins, in its receipt or its `shared_hybrid.policy_digest`; for any other Store, the same Source
Collection, by the Resolution Area its receipts name; and the same build, or two builds a review
in `docs/data/reviewed-resolvers.json` names together, which the Increment declares as
`resolver.build_review`. That review may also move the resolver's variant list, in a
`variant_reference` block whose `from` and `to` each give a `path` and a `sha256`: the Store's
receipt must read back with `from`, and the Increment's receipts must then name `to`. It is for a
Store resolved against a list later engines refuse. It holds from the first build it names to the
second only, every receipt of the Increment needs it, and its checksum is the one the Increment
records. No other setting can move. Generation runs
the same comparisons first, before it resolves. A new
candidate's `release.yaml` names the kept copy of its receipt.

### `increment.yaml`

| Key | Required | Meaning |
|---|---|---|
| `increment` | Yes | Its number, equal to the directory's. |
| `store_id` | Yes | The bundle's id. |
| `status` | Yes | `candidate` → `accepted` → `published`; `candidate` or `accepted` → `withdrawn`. A bundle has at most one open (`candidate` or `accepted`) increment, and its own Release Status stays `validated`. An open increment's drops must be admitted Analyses, and each replacement or re-admission it declares must be carried as a row, whether or not it has an `analyses.tsv`. A withdrawn one keeps its shape checks, and its ids stay held, except the replacements and re-admissions it declared and carried and the adds a later verified publication admitted (`increment.admitted_later`); its drops are history. So a retry of it can publish (#626, #643). |
| `reason` | Yes | Why the increment is made. |
| `created_at` | Yes | When it was emitted. |
| `generator` | When it adds rows | `commands` that produced it, in order, and the generator's `version`. |
| `source_snapshot` | When it adds rows | The frozen Source Inventory and resolution receipt its rows came from, as in `release.yaml`. A Shared Hybrid's increment from several Source Collections records instead `shared_policy_digest`, the digest of the policy every collection shares (`candidate_workflow.shared_policy_digest` of the bundle's own config), and `sources`, one entry per collection it takes rows from: `source_collection_id`, `inventory_snapshot_id`, `inventory_tsv_sha256`, `preflight_report`, `resolver_receipt`, `resolver_receipt_sha256`, `resolver` (`argv`, `settings_digest`, `settings_formula`), `collection_policy_digest` (its own tables and defaults, `candidate_workflow.collection_policy`), `redistribution` (`terms`, `url`, `read_on`, `status`) and `rows`. `bundle-check` refuses a missing or extra key, a repeated collection, a count `sidecars/source_collections.tsv` does not match, in a public Store terms that are not `permitted`, a `read_on` after the increment's `created_at`, a Shared Hybrid's increment that adds rows without `sources`, and `sources` in a bundle whose `release.yaml` declares no `shared_hybrid` (ADR 0046 §2, §6). OGS-00009 is the one exception: it lists `sources`, without `shared_policy_digest`, and takes rows only from the data sets the owner named (ADR 0046, 29 December amendment). |
| `resolver` | When generate-candidate wrote it | `argv`, `settings_digest`, `opengwasdb_version` and `opengwasdb_git_hash`, from the verified receipt's `resolver` block, with `settings_formula: 2` when the receipt's digest holds the settings only (ADR 0045, 27 December amendment). `build_review` is present when the build differs from the bundle receipt's: the review's `recorded` date and `sha256` in `docs/data/reviewed-resolvers.json` (over the review without its `confirmed` mark), and the `from` and `to` builds (`opengwasdb_version`, `opengwasdb_resolver_sha256`). `preflight_report` and `resolver_receipt` name kept copies under the Resolution Area's `evidence/<sha256><suffix>`, so a later resolve cannot change what the Increment recorded. An increment from several Source Collections records only `opengwasdb_version` and `opengwasdb_git_hash`, which every collection's receipt must share; each source's own `argv` and `settings_digest` are in its `source_snapshot.sources` entry. |
| `selection` | When it adds rows | The roster its rows are reconciled to: `path`, `sha256` and `n`. |
| `require_added` | No | Ids the increment must admit; ruling 6 names GCST90132314 for OGS-00011's first. |
| `drops` | No | Each `{analysis_id, reason, defect}`: an Analysis the bundle admits, to remove. |
| `replacements` | No | Published Analyses rebuilt from a repaired source under their own ids (ADR 0046 §11). Each entry is `{fault, issue, repaired, analysis_ids}`: `repaired` names the build inputs the repair changed (`checksum`, a scale column, or a count column; see below), and `filter_evidence` says why whether a MAF or INFO filter applies changed, where it did. `moved_filters`, `{maf_threshold or info_score_threshold: new floor}`, declares a reviewed floor the replacement raises, with `filter_evidence` its reason; `repaired` may then be empty. One entry names one fault, so 70 replacements of two faults are two entries. Absent, not empty, when there are none. |
| `readmissions` | No | Excluded audit rows the bundle never admitted, admitted now under their own ids (ADR 0046 §8). Each entry is `{changed, evidence, analysis_ids}`: what changed since the exclusion, and where its new evidence is. `never_admitted` says why release.yaml's mention of an id is not a removal, where it names one. Absent, not empty, when there are none. |
| `erratum` | When a drop has `defect: true`, or it replaces | `{issue, text}`: a defect removal is a Release Erratum (ADR 0005), and every replacement is listed in one (ADR 0046 §11). |
| `acceptance` | From `accepted` on | The owner's: `accepted_by`, `accepted_at`, `reviewed_analysis_ids` (exactly the increment's row ids and drop ids) and `content_sha256`. |
| `accepted_warnings` | No | Each `{message, accepted_by, accepted_at}`: a validation warning the owner accepted by its exact text, after a refused publication. |
| `corrections` | No; refused for now | A same-ID correction, each exactly `{analysis_id, outcome, reason}`, with `outcome` `imputation_corrected` or `study_count_n_excluded` (ADR 0045, 17 December amendment). The key's presence, with any value, fails `bundle-check` and the fold. Only `ogstores.correction.rehearse` reads it, in memory (#626). The third outcome, `effect_scale_corrected`, is never declared here: it is its own release (ADR 0046 §10), published by `publish-correction` from a table kept under the bundle's `corrections/`. |
| `published` | Exactly when `published` | Written by the route: `release_id`, `source_release_id`, `increment_release_id` (null for a drop-only splice), `source_fingerprint`, `published_at`, `archive`, and the `manifest_sha256` and `exclusions_sha256` of the `work/` files it wrote. When its fold changed the bundle's generated not-imputed declaration, `not_imputed: {sha256_before, removed, sha256_after}` too: the binding it replaced, the named Analyses its drops took out, and the binding it left (`null` once the last name went). The register record's `increments` entry carries the same; see [Not-imputed table](spec/store-release-workflow.md#not-imputed-table) (#618). For a Dense Store it also carries what the splice did on the Store's fixed Variant Axis (opengwasdb ADR 0125). An add gives `increment_rows` (each added Analysis's `rows_read` and `off_axis`, the rows whose variant has no row there), `release_note`, which sums them, and `eaf_baselines_filled`. A drop gives `n_rows_without_observation`, the variants no kept Analysis observed, and `n_empty_rows`, those that hold nothing at all. The Validation Record's and register record's `increments` entries carry the same. |

### An Increment's own `sidecars/not_imputed.json` and `sidecars/source_lifts.tsv`

`not_imputed.json` is the Increment's own Observed-Only decisions: the names its collection's
`release_policy.not_imputed` gives for the Analyses it builds, with their reasons. `bundle-check`
refuses a name it does not build. Its plan passes the file to the completion as
`--not-imputed`, in place of the parent's, and the fold adds the names to the bundle's table,
adding `build.yaml`'s `not_imputed` binding where the bundle had none. A Dense bundle's Increment
may carry none, because `complete-dense` takes no such table. The publication's
not-imputed evidence then also carries `added`, and `sha256_before` is `null` where there was
no table.

`source_lifts.tsv` (also a bundle sidecar) lists each row whose file was lifted from GRCh37
(ADR 0046 §3): `analysis_id`, `original_sha256`, `sha256` (the row's `checksum`),
`chain_sha256`, `source_reference_sha256`, `target_reference_sha256`, `converter`,
`rows_read`, `rows_lost`, `lost_by_reason` (canonical JSON, adding to `rows_lost`) and
`receipt_sha256`, from the Acquisition Manifest's `lift` cell. The fold creates it where the
bundle has none.

### `sidecars/source_collections.tsv`

A Shared Hybrid's increment from several Source Collections names each row's here:
`analysis_id` and `source_collection_id`, one line per row of its `analyses.tsv`,
admitted or refused. `bundle-check` refuses a row named twice or not at all, a
name that is not a row, and a collection `source_snapshot.sources` does not list.
Like `source_readiness.tsv` it stays in the increment and is never folded, so the
Store's sources are the bundle's own and those its published increments name
(`ogstores.increment.store_sources`). An increment from one Source Collection
carries none.

`content_sha256` is `ogstores.increment.content_sha256`: the sha256 of a
path-sorted listing of `<sha256>  <relative path>` for every file of the
increment except `increment.yaml`, plus `<sha256>  increment.yaml#declaration`,
the sha256 of `increment.yaml` in canonical JSON without `status`, `acceptance`,
`accepted_warnings` and `published`. Any change to the files or the declaration
after acceptance fails `bundle-check` until the owner accepts it again.

### `source-record.json`

The attestation `splice-release --source-record` reads (opengwasdb ADR 0109
§3, §9), written by `python3 -m ogstores.source_record <id> --increment N
--attested-by … --variant-reference-sha256 … --ld-panel-digest …` into a
candidate increment, from the published release's records:

| Key | From |
|---|---|
| `rsid_conflict_policy` | `records/build.json` argv `--on-rsid-conflict`, equal to `validation.yaml` `observed.rsid_conflicts.policy` |
| `source_assembly` | the effective assembly of every admitted `work/analyses.tsv` row (its `source_assembly`, else the build's `--source-assembly`), one for all, agreeing with each row's `source_genome_build`, which must not be blank |
| `variant_reference_sha256` | the owner's attested digest |
| `reference_panel_sha256` | `null` when the build took no `--reference-panel`; otherwise the owner's attested digest |
| `ld_panel_digest` | the owner's attested `opengwasdb ld-panel-digest` output |
| `indexed_subsets` | for each subset `build.yaml` declares, its `completion-indexed-subset-<name>.json`'s `--variant-list` and `--overflow-only`; a declared subset without its record refuses |
| `attested_by` | the owner |
| `evidence` | for each attested key, the record and field it was read from, or "owner attestation" with the recorded path; for `indexed_subsets`, one entry per subset. `bundle-check` refuses an empty or incomplete `evidence`, a `variant_reference_sha256` that is not a sha256, and a `reference_panel_sha256` that is neither null nor one |

For a 0.4.0 source, the attestation checks the Reference-Completed Hybrid
through `opengwasdb info --format json --fingerprint` and checks its identity
against the Validation Record. The effective source assembly for every
Analysis must match the GRCh38 reference assembly. Build and Completion
Step Records must name the same Byte Genome and derived dbSNP paths.

A Store published by a same-ID correction (ADR 0045's amendment) has no
`records/complete.json`, so the command refuses it (`no step record with an
argv at …/records/complete.json`). Its first Increment's `source-record.json`
is written by hand to this table and attested by the owner (#619).

| Additional 0.4.0 key | From |
|---|---|
| `format_version`, `store_id`, `release_id`, `source_fingerprint` | the published engine `info` result |
| `cpra_normal_form` | the exact root declaration for VCF-normalised ALT-signed GRCh38 keys |
| `dbsnp` | recorded naming identity projected to `build`, `reference`, `table`, `vcf_sha256` and `merged_sha256` |
| `dbsnp_inputs` | an owner-attested SHA-256 for every consumed file, supplied with repeated `--dbsnp-input-sha256 dbsnp/FILE=SHA256` options |
| `variant_reference_sha256`, `reference_panel_sha256` | the owner's attested digests, with explicit null for an input absent from the Build |
| `ld_panel_digest` | published Completion provenance checked against the recorded panel and ancestry |

**Columns at their first use.** A bundle may predate an optional column that its
new rows need. The increment then adds it after the bundle's own columns, in this
order: `source_reader_capability`, `source_assembly`, `source_url`,
`downloaded_file`, `info_score_threshold`, `imputation_score_column`,
`imputation_score_kind`, `imputation_score_provenance`, `maf_threshold`,
`p_value_test`, `sample_size_column_exclusion_reason`, `eaf_source`. The fold gives every older row what the engine reads
an absent column as: the literal `NaN` for the two filters, blank for the rest
(`increment.FIRST_USE_ROW_COLUMNS`). So a bundle built from one kind of file, as
OGS-00009 was from GRCh37 GWAS-VCF, takes rows in another format or on another
assembly. `source_assembly` (`hg19` or `hg38`) is what the engine reads a row's
positions on, else the Build Recipe's `source-assembly`. An admitted row of an open
increment whose `source_genome_build` names another assembly than that is refused,
because its positions would be lifted over wrongly.

**A Dense Store's record** also omits `source_assembly`, `variant_reference_sha256` and
`reference_panel_sha256`, and is refused with any of them: its Increment is placed on the Store's own
Variant Axis, whatever its sources' assembly (opengwasdb ADR 0125 §5). `dbsnp_inputs` is then the one
fact the release itself may not record. Each subset's `overflow_only` is `refuse`: a Dense Store has no
Overflow.

The 0.4.0 record omits `rsid_conflict_policy`. It keeps the Registry's
`indexed_subsets`, owner and evidence fields. Pass `--reference-evidence`
to identify the frozen build evidence or explicit owner attestation for
the physical input digests. The writer records that evidence and compares
any matching digests already recorded by the Build. The engine checks the
current files against these pins before opening an Increment. Acceptance
covers the attestation bytes, and the record must be a regular file.

### What the contract checks

`bundle.check` (and so `pixi run bundle-check` and the emit) holds every
increment to ADR 0045 §4: the declaration's keys, numbering and status; at most
one open increment, on a validated Reference-Completed Hybrid or 0.4.0 Dense bundle; with the previous
bundle given, a legal transition for each increment and none removed; at least
one row in its `analyses.tsv`, in the bundle's columns (plus, last, any optional
columns it is the first to use, below), passing the bundle's
Analysis and Quality Check rules, with strictly read `exclude_from_build` flags
and ids new to the bundle and every earlier increment, unless declared as a
replacement or re-admission; its own `quality_checks.tsv` and `exclusions.tsv` where the
bundle carries them; non-blank ancestry evidence for every row when the bundle
carries `sidecars/ancestry.tsv`; drops of admitted Analyses only; `require_added`
admitted; the acceptance bound to its ids and bytes; an attested
`source-record.json` from `accepted` on; and, once published, its rows folded
into `analyses.tsv` in its order, after every earlier increment's rows, and its
drops excluded.

**Replacements and re-admissions** (ADR 0046 §8, §11; #643). While the increment
is open, each declared id has exactly one admitted row in its `analyses.tsv`,
and is declared once, never also dropped. A replacement names an Analysis the
bundle admits; a re-admission names an excluded audit row that was never
admitted, so a row an increment dropped never comes back this way. Before
increments existed, a published Analysis was removed by a forced rebuild, and
only release.yaml's notes record it (OGS-00033's GCST90278111); a re-admission
of an id release.yaml names is refused unless its entry's `never_admitted` says
why the mention is no removal. A row refused
at resolution fails the increment by name: a replacement never turns into a
drop. So does an admitted replacement or re-admission whose own row in the
increment's `sidecars/quality_checks.tsv` reports a failed check, whoever
rendered it. A replacement keeps the Analysis: its identity (`analysis_id`,
`source_analysis_id`), Trait (`source_label`, `analysis_label`,
`trait_ontology_label`, `trait_ontology_id`, `trait_ontology_mapping_method`),
publication (`publication_doi`, `publication_pmid`, `consortium`,
`first_author`) and sample (`source_ancestry_label`, `sample_size_scope`,
`analysis_group_id`) refuse, naming the column. A repair changes at least one
build input, names each it changes in `repaired`, and changes each it names, so
an unchanged source under an unchanged scale never publishes as a repair
(`increment.REPLACEMENT_BUILD_INPUTS`): the source's `checksum`; the scale
(`original_effect_scale`, `original_sd`, `original_sd_method`,
`stored_effect_scale`); and the case counts (`n_cases`, `n_controls`,
`sample_size_kind`, `sample_size`). The counts are case-count semantics only:
`sample_size_kind` changes only to `case_control` with a corrected count, and
`sample_size` only to the sum `n_cases + n_controls` of corrected counts, for
the same sample. The resolved filters (`maf_threshold`,
`info_score_threshold`) keep their values; a change in whether one applies (a
number to `NaN`, or back) needs the entry's `filter_evidence`. A floor moves
from one number to another only where the entry's `moved_filters` names that
column and the new value, the new floor is above the old, and
`filter_evidence` gives the reason (owner's decision, 27 December 2026; ADR
0046 §11). That move is itself the replacement's change, so a replacement may
keep its published source; a declared move the row does not make is refused.
The reviewed floor reaches the row through
`release_policy.maf_threshold_overrides`. The repair may
also change the source file's other columns (`source_file`,
`source_reader_capability`, `source_url`, `source_bundle_id`, `downloaded_file`,
`checksum_algorithm`, `size_bytes`) and the resolution's (`assigned_ancestry`,
`ancestry_assignment_method`, `imputation_score_*`, `inclusion_reason`). Any other column refuses until it is placed on one of
these lists, `license`, `source_genome_build`, `p_value_test` and
`sample_size_column_exclusion_reason` among them. `eaf_source`, whose allele
frequencies the Analysis holds, is never changed by a replacement; a re-admission
may set it. A blank cell, and a bundle without the column, mean the study's own
(opengwasdb ADR 0123), so a replacement that writes `study` over a blank keeps
it. The generator renders `reference_panel` for a source the LD panel's
frequencies were filled into (#640), read from the `<id>.frequency.json` record
beside it, and blank otherwise; the column appears when any row has the panel's.
A bundle older than the column gains it from the first increment that carries
it, last in that increment's header: the fold adds it to the bundle, blank for
every older row, and increments published before it still check without it
(`ogstores.increment.header_fits`). Publication reads a kept Analysis blank
there as the published one (`amendment.increment_changes`). Every later increment carries it. Staging holds the build to the declaration: before any step runs, every
replacement's `source_file` is hashed against its accepted sha256, whatever its
`repaired` names, because the engine reads the file and does not hash it, and a
file re-acquired at its path after acceptance would otherwise be built as the
repair. One parallel pass over 1,120 OGS-00011 sources (444 GB) took 75 s, so
additions and re-admissions are not hashed: their bytes at build time are not
checked against their accepted checksum. After the splice the staged Store's own `analyses.tsv` must hold each
replaced Analysis once, with the scale and count columns its repair named. `superseded/` must hold
exactly the bundle's current rows for the declared ids (`ogstores.increment.superseded`).
An increment that also declares `corrections` is refused.

ADR 0045's amendment of 17 December 2026 (#625) records the conditions under which a future correction may keep its Store and Analysis IDs. Until #626 and #627 implement them, an increment with a `corrections` key fails the contract, whatever the key's value, and the checks above are otherwise unchanged. #627 adds one check here: the staged release's `release_id` is one the Store has never served, archived releases included.

`ogstores.correction.rehearse(bundle, n, reviewed_sample_size_exclusions=…)` checks a declared correction and folds it in memory only, through the same fold. It never writes. Its contract is [docs/spec/increment-correction-rehearsal.md](spec/increment-correction-rehearsal.md). It reports every refusal at once:

- **The declaration.** Each entry has exactly its three keys, and no id is coerced. Earlier increments' declarations are held to the same shape. An increment that declares a correction carries only its declared replacements, with no add or drop.
- **The replacement row.** It replaces only an admitted Analysis, once, and is not excluded. It keeps the source, the Trait, the selection and the headline sample size. For `study_count_n_excluded`, its `sample_size_column_exclusion_reason` and the declaration's `reason` both equal the reviewed reason the generator reads (`release_policy.sample_size_column_exclusions`), looked up by `source_analysis_id`, else `analysis_id`. It never replaces a reason the row already carries. A bundle without that column must be regenerated from its reviewed inputs first.
- **The sidecars.** They name only the increment's own rows, once each in a one-row-per-Analysis sidecar. They carry no exclusion for the replacement, a row in every sidecar the predecessor had one in, and the same target identity.
- **Earlier increments.** Every published increment's active rows still match its own sidecar evidence. A declaration supersedes an earlier row only when its increment carries the actual replacement row, and the same underlying Analysis as the predecessor's retained evidence.
- **The folded outcome.** Exactly one active row per retained and corrected id, no exclusion row for an active id, one row per Analysis in a one-row sidecar and, given the reviewed mapping, only reviewed opt-outs of per-variant N. The rehearsal reads the bundle again from its files, so eligibility is judged on the bytes it folds.

The fold moves the replacement after the kept rows, renumbers `analysis_index`, and swaps exactly that Analysis's sidecar rows.

### The Validation Record of an incremented release

The increment route's republication carries every block the replaced record
had, and appends to an `increments` list, one entry per publication:
`increment`, `bundle`, `reason`, `release_id`, `source_release_id`,
`source_fingerprint`, `increment_release_id`, `added` (the splice's, as the
Store's own lineage records it: replaced and re-admitted ids are in it, since
the engine adds each anew), `dropped` (each declared drop's id and reason; a
replaced id is not one), `erratum` (with `replaced`, every replaced id, when the increment
replaces), `replaced` (each `{analysis_id, fault, issue}`) and `readmitted`
(each `{analysis_id, changed, evidence}`) when declared, `n_analyses_before`, `n_analyses_after`,
`n_variants_before`, `n_variants_after`, the count of rsID and `source_alid`
changes, `accepted_warnings`, `steps` (each `{step, record, elapsed_s}`),
`elapsed_s`, the splice's phase timings, `manifest_sha256`,
`exclusions_sha256`, `archive` and `published_at`. `observed.release_id` is the
new release's, and `observed.build_elapsed_s` is the sum of that release's own
steps, not a cumulative total. The register record carries the same
`increments` list. The membership check (`amendment.membership_changes`) holds
the published `work/` files to that list's last entry while the lineage is live,
and compares excluded Analyses with their reasons; a forced rebuild's register
record carries no `increments`, and the baseline starts again from it.

## `summary.yaml`

Every bundle carries a generated `summary.yaml` review view, written by the
`index` rule and checked for drift in CI. It is derived solely from
`analyses.tsv` and is not declared metadata or an input to building a Store
Release: constants stay verbatim, varying identifiers become `mixed (n)`,
varying quantities become `min-max`, varying URLs become their common
host/path prefix, and a missing column, an empty table, or any empty value
renders as `NA` (zero is not absence). The same values are published in the
master list. See `bundle.summarise()` and [ADR 0014](adr/0014-release-manifest-bundles.md).

## Sidecars

Generated evidence lives under `sidecars/` inside the bundle. Sidecars are
Phase B outputs; `bundle.check()` does not validate their fields, so a Manifest
Generator is responsible for emitting them consistently. The one exception is
the [Quality Check sidecar](#quality-check-sidecar), which is part of the
Release Bundle contract: optional, but validated whenever it is present.

### Ancestry sidecar

Suggested path: `sidecars/ancestry.tsv`. One row per Analysis when ancestry
assignment was attempted or source ancestry required mapping.

| Field | Required | Description |
|---|---:|---|
| `analysis_id` | Yes | Registry Analysis ID matching `analyses.tsv`. |
| `source_analysis_id` | No | Upstream analysis identifier, when the Source Collection provides one. |
| `source_ancestry_label` | No | Upstream ancestry label. |
| `assigned_ancestry` | No | Final assigned ancestry used for routing. |
| `ancestry_assignment_method` | Yes | Same controlled value as `analyses.tsv`. |
| `ancestry_reference_id` | No | Reference panel/catalogue used for AF-based assignment or MAF fallback. |
| `af_overlap` | No | Number or proportion of variants overlapping the reference panel. |
| `dominant_superpop` | No | Dominant reference super-population. |
| `dominant_proportion` | No | Estimated dominant ancestry proportion. |
| `runner_up_margin` | No | Difference between dominant and runner-up proportions. |
| `nnls_residual` | No | Residual from mixture fitting, when used. |
| `gate_reason` | No | Pass/fail or exclusion reason from the ancestry assignment gate. |
| `ancestry_prop_*` | No | Optional family of columns for estimated reference ancestry proportions. |
| `source_assigned_mismatch` | No | `true` when source label and AF-based assignment disagree. |
| `ancestry_notes` | No | Free-text notes for review dashboards. |

### SD-estimation sidecar

Suggested path: `sidecars/sd_estimation.tsv`. One row per Analysis whenever
effect-scale validation was attempted, passed, warned, failed, or explicitly
skipped. Skips are always explicit and reasoned; an Analysis with no
source-provided or reference-derivable allele frequencies, no configured
reference resource for its assigned ancestry, or a non-quantitative
`stored_effect_scale` (`log_or`, `log_hazard`) still gets a row, with
`status = skipped` and a `skip_reason`.

| Field | Required | Description |
|---|---:|---|
| `analysis_id` | Yes | Registry Analysis ID matching `analyses.tsv`. |
| `source_analysis_id` | No | Upstream analysis identifier, when the Source Collection provides one. |
| `status` | Yes | `passed`, `warning`, `failed`, or `skipped`. |
| `skip_reason` | No | Reason code when `status = skipped`, for example `non_quantitative_effect_scale`, `no_retained_variants`, `no_reference_resource_for_ancestry`, or `low_overlap`. |
| `af_source` | No | `source`, `reference`, or empty when no AF source was used. Source-provided AF is preferred whenever usable; reference AF is a fallback used only when source AF is missing, empty, or otherwise unusable. |
| `ancestry_reference_id` | No | Reference Resource `resource_id` used for reference MAF, when `af_source = reference`. |
| `original_sd` | No | Resolved phenotype SD written to `analyses.tsv`. Left as the source-declared value (unchanged) for `original_sd_method = declared_standardised`; populated from the estimate for `estimated_from_source_maf` / `estimated_from_reference_maf` when diagnostics pass. |
| `original_sd_method` | Yes | Same controlled value as `analyses.tsv`. |
| `n_variants_considered` | No | Number of retained source rows examined for this Analysis. |
| `n_variants_overlapping` | No | Number of considered variants with a same-position AF value available. |
| `n_variants_excluded_ambiguous` | No | Number of overlapping variants excluded because the allele pair was palindromic/strand-ambiguous. |
| `n_variants_excluded_mismatch` | No | Number of overlapping variants excluded because the alleles did not correspond to the reference in either orientation, or were not a usable single-nucleotide pair. |
| `n_variants_excluded_missing_af` | No | Number of source rows excluded because the source-provided allele-frequency value was missing or unusable (`af_source = source` only). |
| `n_variants_excluded_maf` | No | Number of safely aligned variants excluded for falling outside `maf_min`/`maf_max`. |
| `n_variants_retained` | Yes | Number of variants actually used to compute the implied-SD summary. |
| `maf_min` | No | Minimum MAF bound used for variant selection. |
| `maf_max` | No | Maximum MAF bound used for variant selection. |
| `implied_sd_median` | No | Robust (median) summary of per-variant implied phenotype SD, computed from standard error, sample size, and MAF. |
| `sd_dispersion` | No | Robust dispersion diagnostic (median absolute deviation over median) for implied-SD estimates across retained variants. |
| `estimator_version` | No | Estimator package version, git commit, or script hash. |
| `sd_notes` | No | Free-text notes for audit or review dashboards, including the reason for a `warning`/`failed` status. |

### Source-readiness sidecar

Suggested path: `sidecars/source_readiness.tsv`. Written by the resumable
candidate workflow (issue #153). One row per **frozen Source Inventory** row —
all of them, not only release members — with the inventory's columns plus two
derived ones. It is the audit that keeps the inventory's readiness evidence
distinct from successfully selected membership: a reviewer can see that a
non-ready input stayed a discovery fact, and why each ready input is or is not a
release member.

| Field | Required | Description |
|---|---:|---|
| *(inventory columns)* | Yes | The frozen Source Inventory's own columns (`analysis_id`, `readiness_status`, `data_file`, `sha256`, ...); see `resources/inventories/README.md`. |
| `duplicate_content_group` | No | When two or more ready accessions share one source checksum, their accession ids joined by `+`; empty otherwise. Duplicates are reported, never collapsed. |
| `candidate_membership` | Yes | `included`, `excluded` (ready but a controlled exclusion), or `not_ready` (never selected). |

### Exclusions sidecar

Suggested path: `sidecars/exclusions.tsv`. Written by the candidate workflow
(issue #153). One row per ready Analysis excluded from a candidate by the
registry's membership policy, so an absence has exactly one machine-checkable
reason. The same reason is carried in the excluded `analyses.tsv` row's
`inclusion_reason` and `exclude_from_build`.

| Field | Required | Description |
|---|---:|---|
| `analysis_id` | Yes | Registry Analysis ID matching `analyses.tsv`. |
| `source_analysis_id` | No | Upstream analysis identifier. |
| `study_design` | No | The frozen inventory's `study_design`. |
| `category` | Yes | `ancestry`, `orientation`, `effect_scale`, `resolution`, `metadata`, or `store_composition`. |
| `reason` | Yes | Controlled vocabulary: `resolution_failed`, `effect_consistency_refused` (the resolver measured the stored z against the source's own p-value and refused it, `diagnostics.effect_consistency.refused`; opengwasdb#510, [ADR 0069](https://github.com/opengwas/opengwasdb/blob/main/docs/adr/0069-refuse-an-effect-that-contradicts-its-sources-p-value.md); it is the reason a build's `effect_consistency=refused` error says to exclude by), `ancestry_unassigned`, `ancestry_not_eur`, `ancestry_label_unreviewed` (category `ancestry`: a single-ancestry Hybrid's Analysis whose Source Ancestry Label is mixed or names another super-population, so its fit alone does not admit it, and no `release_policy.ancestry_admissions` row names the file it is read from; ADR 0046 §5, #647), `orientation_failure` (also a panel-filled Analysis whose `release_policy.direction_checks` row is `failed`), `orientation_unreviewed` (category `orientation`: its frequencies are the LD panel's, so the engine cannot test its direction, and no `release_policy.direction_checks` row names the file it is resolved from; ADR 0046 §8, #643), `sd_no_reference_resource_for_ancestry`, `sd_no_qualifying_evidence`, `sd_no_usable_sample_size`, `sd_failed`, `missing_sample_size`, `missing_case_control_counts`, `no_build_eligible_rows`, `effect_placeholder_rows` (a reviewed listing of Analyses whose source writes unestimated effects as a `±2.2e-308` placeholder with `standard_error` 0), `hits_disagree_unreviewed` (category `resolution`: the Resolution Record says its Top Hits by beta/SE and by P disagree, its `detail` gives the record's `n_hits_z`, `n_hits_p`, `n_z_only_far`, `n_p_only_far` and `n_rows_scanned`, and no `release_policy.hits_decisions` row settles it; opengwasdb ADR 0124, #643), `hits_not_measured` (category `resolution`: the record lacks those counts and is not the record the published Analysis was admitted on, matched by `fingerprint_digest` against the Resolution Receipts the release and its Increments name; its `detail` names the build and the missing fields; #643), `reviewed_exclusion` (category `review`: `release_policy.reviewed_exclusions` lists it, the owner's removal, its `detail` the reason and the review that decided it; #643), or `not_maf_filtered` (an otherwise admissible Analysis with no applied MAF floor while `store_composition.require_maf_filtered` is on; [ADR 0033](adr/0033-shared-stores-admit-only-maf-filtered-analyses.md)). |
| `detail` | No | The concrete evidence (assigned ancestry, gate reason, resolver error, missing field). |
| `resolver_status` | No | The resolver record's status (`success`, `controlled_failure`, or `missing`). |
| `exclude_from_build` | Yes | Always `true`; the exclusion is enforced at build time per [ADR 0025](adr/0025-registry-filters-excluded-analyses.md). |

Nine of these reasons are written by an exclusion Quality Check (see the
[Quality Check sidecar](#quality-check-sidecar)): `no_build_eligible_rows`,
`effect_placeholder_rows`, `orientation_failure`, the Assigned Ancestry check's
`ancestry_unassigned` and `ancestry_not_eur`, and the four `sd_*` reasons. The
other six are release policy, with no measurement to test:
`resolution_failed` (no Resolution Record), `effect_consistency_refused` (a Resolution Record whose own measurement is a refusal, kept apart so a reviewer can exclude by it), `hits_disagree_unreviewed` (a disagreement the owner has not reviewed), `hits_not_measured` (a Resolution Record without the Top Hits counts: not measured is never a pass, and a hits decision does not admit it. Only the record the published Analysis was admitted on, by its fingerprint, stands without them; an older engine's record for an Analysis new to the Store is held), `missing_sample_size` and
`missing_case_control_counts` (candidate-table metadata), and the Store
Composition Rule's `not_maf_filtered` ([ADR 0033](adr/0033-shared-stores-admit-only-maf-filtered-analyses.md)).

### Quality Check sidecar

Suggested path: `sidecars/quality_checks.tsv`. Written by the candidate
workflow (issue #285; [ADR 0036](adr/0036-manifest-generation-is-one-pipeline-fed-by-source-connectors.md)).
One row per ready Analysis, included or excluded, in `analyses.tsv` order: a
Quality Check's measurement is recorded whether the Analysis passes or not, and
whether or not that check decided its membership.

A **Quality Check** tests one measurement of an Analysis against a threshold,
or, for a status, against the values it accepts. Its consequence is fixed when
the check is declared (`src/manifest_generation/quality_checks.py`): an
**exclusion** makes the Analysis an `exclude_from_build` audit row with the
check's reason (see the exclusions sidecar), and a **warning** keeps it and
records the finding. Every registered check is evaluated for every Analysis.

| Field | Required | Description |
|---|---:|---|
| `analysis_id` | Yes | Registry Analysis ID matching `analyses.tsv`. |
| `exclude_from_build` | Yes | `true` when the Analysis is an audit row, empty when included; as in `analyses.tsv`. |
| `exclusion_reason` | No | The reason that decided the exclusion, whether a Quality Check's or release policy's; empty when included. |
| `<check>` | Yes | The check's result, one of: `passed`; `failed`; `not_applicable`, the check does not apply to this Analysis (a phenotype SD on a `log_or` scale), decided before anything is measured, so it wins over `unmeasured`; `unmeasured`, there is no measurement to test (a record check without a successful Resolution Record); `invalid`, the measurement breaks its contract (an unknown `eaf_orientation`, a non-numeric SD), recorded on an Analysis an earlier rule already excluded; `warning`, an exclusion check's measurement fails its test but a policy the release declared keeps the Analysis and records the finding (only `assigned_ancestry`, below). |
| `<check>_measured` | No | The measurement the result is based on, as the check renders it; empty when there is none. |

The `<check>` column pairs follow the registry's order. The built-in checks are:

| Check | Kind | Stage | Measures | Default threshold | Fails when | Reasons |
|---|---|---|---|---|---|---|
| `build_eligible_rows` | exclusion | `resolved` | the record's `diagnostics.build_eligible_rows` (rows with a finite effect and positive standard error, after any INFO and MAF floor); `unmeasured` when absent, `invalid` when not a non-negative integer | `1` (minimum rows) | fewer rows than the threshold | `no_build_eligible_rows` |
| `effect_placeholder_rows` | exclusion | `resolved` | the reviewed `release_policy.effect_placeholder_exclusions` listing, because OpenGWASDB does not count placeholder rows yet (ADR 0036, clarified by #285); `_measured` is the listing's reason, or `not_listed` | none | the Analysis is listed | `effect_placeholder_rows` |
| `eaf_orientation` | exclusion | `ancestry_read` | the record's `ancestry.eaf_orientation`, `gate_reason` and `eaf_orientation_r`; `passed` and `unverified` pass, no outcome is `unmeasured`, a value outside the vocabulary `invalid`. For a panel-filled Analysis (`eaf_source = reference_panel`) the engine's `unverified` proves nothing, and its `release_policy.direction_checks` row for the file it is resolved from decides (ADR 0046 §8) | none | `eaf_orientation = failed` or `gate_reason = eaf_orientation`; for a panel-filled Analysis, a `failed` row, or no row for its file | `orientation_failure`, `orientation_unreviewed` |
| `assigned_ancestry` | exclusion | `selection` | the record's `ancestry.assigned_ancestry` against the Selection's super-population (`release_policy.selection_superpopulation`, `EUR` for OGS-00011). A record showing no allele frequency (under a MAF request, `diagnostics.maf_rows_missing` equal to `canonical_rows_observed`, with `ancestry_sites` 0) is unmeasurable: with `release_policy.trust_source_ancestry_without_af` its Source Metadata Table `source_superpopulation` stands in, and matching the Selection is a `warning` result (Ancestry Assignment Method `source_trusted_no_af`, #287) | none | no assignment, or not a super-population code, or unmeasurable without the opt-in or a source super-population (`ancestry_unassigned`); a different super-population, measured or trusted (`ancestry_not_eur`) | `ancestry_unassigned`, `ancestry_not_eur` |
| `phenotype_sd` | exclusion | `target_ancestry` | the record's `phenotype_sd` status, reason and estimate; `not_applicable` for `log_or`/`log_hazard`; a non-numeric estimate is `invalid` | none | not a positive finite estimate | `sd_no_qualifying_evidence`, `sd_no_reference_resource_for_ancestry`, `sd_no_usable_sample_size`, `sd_failed` |

A check's **stage** is a precedence slot in the release policy: the policy
settles an Analysis in a fixed order and, at each slot, the first failed
exclusion check there decides. The slot fixes which reason wins when several
apply and what the audit row carries: `resolved` (a successful Resolution
Record, before Assigned Ancestry is read; the row carries none),
`ancestry_read` (Assigned Ancestry read but not yet assessed; the row keeps the
value read), `selection` (Assigned Ancestry tested against the Selection; the
row carries it as `af_assigned` when it is a super-population code) and
`target_ancestry` (the Analysis has the Selection's ancestry, and its
case-control counts when it needs them). Within a slot, registry order decides.
A new check can use an existing slot without a policy change; a new slot is a
change to the release policy.

A measurement an exclusion cannot use is never a silent pass. An `invalid`
result where its check would decide membership stops the run; on an Analysis
an earlier rule already excluded, it is only recorded. An Analysis that nothing
excluded but that an exclusion check recorded as `unmeasured` (or `invalid`) is
refused, naming the Analysis and the check, rather than included untested.

The INFO and MAF floors (`defaults.info_score_threshold`,
`defaults.maf_threshold`) are not Quality Checks, because OpenGWASDB applies
them to rows during Analysis Resolution and neither one decides an Analysis's
membership; their effect is measured by `build_eligible_rows`.

**Contract.** The sidecar is an optional Release Bundle contract file
([ADR 0036](adr/0036-manifest-generation-is-one-pipeline-fed-by-source-connectors.md):
the contract grows per-Analysis Quality Check results). A bundle without it is
valid; every bundle emitted before #285 has none. When it is present,
`bundle.check()` (`_check_quality_checks`) requires:

- the columns `analysis_id`, `exclude_from_build`, `exclusion_reason`, then
  one `<check>`, `<check>_measured` pair per check, at least one, with no check
  named twice;
- one row per `analyses.tsv` Analysis, excluded audit rows included, in the
  same order, and no other row;
- every `<check>` value in the result vocabulary above;
- `exclude_from_build` exactly `true` or empty, agreeing with `analyses.tsv`;
  `exclusion_reason` non-empty exactly when excluded, and, when
  `sidecars/exclusions.tsv` is present, equal to its `reason` for that
  Analysis.

Store Release Build never reads it: membership is already decided in
`analyses.tsv` (`tests/packaging/test_boundary.py` holds this).

### Sparse-region sidecar

Suggested path: `sidecars/sparse_regions.tsv`. One row per retained region for
ragged stores. A region-filtered release carries it from acquisition (#300):
acquisition records each filtered file's plan beside its Acquisition Manifest
(`manifest_generation.region_filtered_acquisition`), checksummed through the
frozen inventory's provenance, and the candidate carries the Selection's rows
verbatim, in acquisition's order, refusing a file changed since the freeze
(`candidate_workflow.acquisition_evidence`). Regions are listed cis, then
significant-trans ranges by chromosome (as text) and start, then any suggestive
ranges likewise, then suggestive
leads and QC-panel chromosomes in file order; `region_id` is
`<analysis_id>__<cis|sig_trans|suggestive|qc_panel>__<nnn>`, numbered per kind.
A release acquired from the retired R generator's files carries that bundle's
own file.

| Field | Required | Description |
|---|---:|---|
| `analysis_id` | Yes | Registry Analysis ID matching `analyses.tsv`. |
| `region_id` | Yes | Stable region identifier within the Analysis. |
| `region_kind` | Yes | Controlled value such as `cis`, `significant_trans`, `suggestive_trans`, `qc_panel`, or `manual`. `qc_panel` rows (issue #28/#30) mark the fixed QC panel's positions retained unconditionally, regardless of significance; unlike the signal-driven kinds, `pvalue_threshold`/`lead_variant_id`/`target_id` are not applicable and are left blank. |
| `chromosome` | Yes | Chromosome name in source coordinates. |
| `start` | Yes | 1-based inclusive region start. |
| `end` | Yes | 1-based inclusive region end. |
| `source_genome_build` | Yes | Genome build of the region coordinates. |
| `target_id` | No | Gene, analyte, or other target defining the region. |
| `target_label` | No | Human-readable target label. |
| `lead_variant_id` | No | Lead variant for signal-defined regions. |
| `pvalue_threshold` | No | Threshold used to define signal-derived regions. |
| `n_variants_retained` | No | Number of variants retained in the filtered source file for this region. |
| `region_policy_id` | Yes | Named sparse-region policy declared in generator configuration. |

### Filter-summary sidecar

Suggested path: `sidecars/filter_summary.tsv`. One row per region-filtered
source file, carried from acquisition as the sparse-region sidecar is (#300).
A release acquired from the retired R generator's files carries that bundle's
own file, whose further columns (`attempt`, `retry_count` and per-run timings)
the shared filter does not write, so the same files give the same bytes.

| Field | Required | Description |
|---|---:|---|
| `analysis_id` | Yes | Registry Analysis ID matching `analyses.tsv`. |
| `status`, `error` | Yes | `ok` and blank for a filtered file. |
| `source_url` | No | Where the original was fetched from. |
| `downloaded_bytes` | No | The original's size. |
| `input_rows` | Yes | Source rows with a position and a p-value. |
| `retained_rows`, `retained_fraction` | Yes | Rows kept, and their fraction of `input_rows` to 6 decimal places. |
| `cis_rows` | Yes | Rows kept in the cis window (0 for a signals-only policy). |
| `significant_trans_regions`, `significant_trans_rows` | Yes | Merged significant-trans ranges and the rows kept in them. |
| `suggestive_leads` | Yes | Suggestive leads kept. |
| `qc_panel_rows` | Yes | Rows kept at QC-panel positions. |
| `output_file`, `output_bytes`, `checksum_algorithm`, `checksum` | Yes | The filtered file, as the Acquisition Manifest records it. |

### Source-repairs sidecar

Path: `sidecars/source_repairs.tsv` (ADR 0046 §9, #643). One row per Analysis
of the Selection whose file is a repaired copy, from its Acquisition Manifest
lineage, named by the Store's `analysis_id`; written only when one is, so every
other bundle carries what it did. `bundle.check()` holds each row to
`analyses.tsv`: the Analysis is a row, named once, with a repair and the
original's checksum, and `sha256` is that row's `checksum`. A row of a counted repair
(`linear_0_1`, `neff_z_to_log_or`, `per_genotype_sd_standardised`, `per_genotype_sd_lmor`) must
record the `parameters` its copy was made with.

An Increment carries the rows of its own Analyses that read a repaired copy,
held to its rows the same way. Its fold appends them, and creates the file in a
bundle that has none; a replaced Analysis's old row goes, so a replacement from
an unrepaired source takes its Analysis out of the record. A repair published
through an Increment therefore leaves the bundle as rebuildable as a fresh
generation.
A forced rebuild of a release that `opengwasdb rescale-effects` corrected by
`linear_0_1` goes ahead only when the corrected Analysis's row reads the copy
this sidecar names (`ogstores.amendment`): its file holds the 0/1 effects
otherwise, and the rebuild would store SEs `1/(k(1-k))` times too small under
the corrected labels. The copy's recorded case fraction must also be the one
the row's `n_cases` and `n_controls` give: a copy made with other counts
(GCST90029031's first, k 0.414 where the approved counts give 0.121) would
store effects on another scale than the counts beside them. Manifest
Generation makes the same comparison with `release_policy.effect_scale_decisions`
before it resolves the Analysis. The gate holds each row only to the corrections
that rescaled it: corrections are placed in publication order as the fold places
them (`increment.correction_placements`), so a row an Increment published after
a correction, such as a replacement of a rescaled Analysis with counts of its
own, answers to the later corrections alone (`increment.row_publications`).

| Field | Required | Description |
|---|---:|---|
| `analysis_id` | Yes | Registry Analysis ID matching `analyses.tsv`. |
| `repair` | Yes | The repair (`source_repair.REPAIRS`): `se_from_p`, `se_from_p_single_cohort`, `per_genotype_sd`, `per_genotype_sd_standardised`, `per_genotype_sd_lmor`, `linear_0_1`, `neff_z_to_log_or`, `reverse_effects`, `reverse_common_allele`, `reverse_swapped_z`, `beta_in_odds_ratio`, `blank_chromosome_x`, `z_to_beta`, `or_to_log_or` or `inverse_se`. |
| `fault` | Yes | The reviewed fault it corrects. For `z_to_beta`, `effect_is_a_z_score`: the Analysis's SD units are estimated from Z-scores by the repair, not given by the source, although its `analyses.tsv` row says `declared_standardised` beside `original_effect_scale` `z_score` (ADR 0046 §9). |
| `original_sha256` | Yes | The original file's checksum. |
| `sha256` | Yes | The repaired copy's checksum: the row's `checksum`. |
| `parameters` | For the counted repairs: `linear_0_1`, `neff_z_to_log_or`, `per_genotype_sd_standardised` and `per_genotype_sd_lmor` | What the copy was made with, one canonical JSON object from its Acquisition Manifest `repair_parameters`: `case_fraction`, and for `neff_z_to_log_or` also `neff_expected` (4Nk(1-k)). Blank for the other repairs. |

### General derivation sidecar

Suggested path: `sidecars/derivations.tsv`. Use only when compact
`analyses.tsv` fields need additional evidence that does not belong in a
specialised sidecar.

| Field | Required | Description |
|---|---:|---|
| `analysis_id` | Yes | Registry Analysis ID matching `analyses.tsv`. |
| `field` | Yes | Manifest field being explained. |
| `value` | No | Resolved value written to the manifest. |
| `method` | Yes | Controlled or script-local method name. |
| `evidence` | No | Compact evidence string or URI. |
| `notes` | No | Free-text notes for audit. |

## Source connector files and freeze

A Source Collection plugs into Manifest Generation through files, never through
code the pipeline calls ([ADR 0036](adr/0036-manifest-generation-is-one-pipeline-fed-by-source-connectors.md)).
Two of them meet at freeze (`python3 -m manifest_generation.freeze`, #283):

- the **Source Metadata Table**: one row per intended Analysis in canonical
  columns -- `source_analysis_id` (the only required one), Source Trait Label
  and ontology terms, Source Ancestry Label and super-population, study
  design, declared effect scale, sample size and case counts, genome build,
  Publication Metadata, licence, a provider grouping (`store_key`) and
  optional target columns for single-target Analyses;
- the **Acquisition Manifest**: per Analysis, the file acquisition produced --
  location, size, sha256, source URL, metadata sidecar, lineage for a
  reformatted file -- or the readiness status recording why there is none.

A release config's **Selection** (`all`, an `analyses` list, or a `where`
rule) picks the Analyses one release takes. Freeze reconciles them, fails on a
selected Analysis with no manifest row, a row no Analysis claims or a
duplicate, keeps an explained absence as a non-ready inventory row, and writes
the Source Inventory with the selected connector rows frozen beside it.

[`docs/spec/source-connectors.md`](spec/source-connectors.md) specifies every
column, the vocabularies, the GWAS Catalog adapter and writer, the Selection
grammar and the frozen inventory's provenance.

## Manifest Generator configuration

The blocks below are **Phase B generator configuration**, not Release Bundle
fields. They are recorded here because they determine the sidecar and
`validation.yaml` evidence a generator writes into a bundle. A generator's
config also carries its selection and output settings; the blocks that affect
release metadata are documented here.

### Source Inventory selection

Phase B selects release membership from a **frozen Source Inventory** rather
than from a glob over an acquisition mirror (issue #151). That directory's
[README](../resources/inventories/README.md) is the authority on the inventory's
columns, its readiness vocabulary and the freeze/preflight commands. A generator
config names the snapshot it selects from and the acquisition output that
snapshot was frozen from:

| Field | Required | Description |
|---|---:|---|
| `source.source_collection_id` | Yes | The Source Collection string recorded on the release, `gwas-catalog-ssf` for the GWAS Catalog GWAS-SSF collection. |
| `source.store_key` | Yes | The candidate-pool key this release's Analyses were selected from. Every inventory row must belong to it. |
| `source.ancestry_group` | Yes | The source-declared ancestry group the pool is scoped to. Provenance, never a substitute for Assigned Ancestry. |
| `source.candidates` | Yes | The candidate table the pool came from. Generated and not tracked in git, so the freeze records its checksum to pin the selection scope. |
| `source.inventory.snapshot_id` | Yes | The snapshot's identity. Must equal the inventory file's stem and the provenance sidecar's `snapshot_id`. |
| `source.inventory.path` | Yes | `resources/inventories/<snapshot-id>.tsv`. |
| `source.inventory.provenance_path` | Yes | `resources/inventories/<snapshot-id>.meta.yaml`, the sidecar whose `inventory_tsv_sha256` binds the TSV to the bytes that were frozen. |
| `source.inventory.freeze_inputs` | Yes, for a GWAS Catalog config (a pre-#287 key) | The ordered `{role, path}` acquisition status manifests, earliest pass first. Only the GWAS Catalog's `src/manifest_generation/providers/gwas_catalog/write_acquisition_manifest.py` reads it (#347): it overlays the passes into the **Acquisition Manifest** and its pass lineage, before freeze, and `freeze` then reads that manifest like any other source's. It is therefore required wherever that writer is given `--config`, and the writer refuses a config that declares none rather than defaulting to one pass. No shared module reads this key, and a release config names its connector files under `source_collection.connectors` instead (`docs/spec/release-config.md` maps the pre-#287 keys). Order is the precedence rule: a later pass is authoritative for every `analysis_id` it covers, and it may not regress a ready Analysis to a non-ready one. |

Which `readiness_status` values count as a usable source is **not** a config
key: it is owned by `src/manifest_generation/source_inventory.py`
(`READY_STATUSES`: `ok` and `already_present`), so the vocabulary has one
spelling rather than one per generator config. An unknown status fails rather
than defaulting to unavailable.

### Method tiers per study design

A release whose pool mixes study designs cannot carry one release-wide
`stored_effect_scale`: a quantitative trait on the SD scale and a case-control
trait on the log-OR scale need different tiers. `defaults.by_study_design`
declares one tier per `study_design` value the inventory may carry:

| Field | Required | Description |
|---|---:|---|
| `defaults.by_study_design.<study_design>.stored_effect_scale` | Yes | Controlled `analyses.tsv` vocabulary: `sd`, `log_or`, or `log_hazard`. |
| `defaults.by_study_design.<study_design>.original_effect_scale` | Yes | The source's own scale before OpenGWASDB rescaling. |
| `defaults.by_study_design.<study_design>.original_sd_method` | Yes | The phenotype-SD tier: an estimable method for a quantitative design, or `binary_trait`/`unavailable` where SD estimation does not apply. |
| `defaults.by_study_design.<study_design>.sample_size_kind` | Yes | `total`, `case_control`, `effective`, or `variant_level`. |

A ready Analysis whose `study_design` has no declared tier fails preflight,
naming the design and the number of Analyses affected: guessing a tier is the
silent-failure class this repository exists to prevent. `runtime.cores` (the
planned worker count, capped per release) and `runtime.min_free_gb` (the free
space preflight requires under `output.work_root`) are checked the same way.

### Metadata resolvers

A metadata resolver is a small, independently callable module owned by one
Source Collection (`gwas-catalog-ssf`, `opengwas-gwas-vcf`, ...) that resolves
the interpretation-bearing fields `derive` cannot safely infer from the raw
summary-statistics file alone: `stored_effect_scale`, `sample_size_kind`,
`sample_size`, `n_cases`, and `n_controls`. Resolvers read the provider's own
authoritative study/analysis metadata (a study table row, an API response, an
endpoint manifest) — never the summary-statistics file itself, which may
disagree with or omit this metadata (see issue #15's `ieu-a-7` example, where a
GWAS-VCF `##SAMPLE` header declares `StudyType=Continuous` for a study the
source API correctly reports as case-control).

Conventionally, resolver modules live beside their provider, under
`src/manifest_generation/providers/<provider>/`, one file per Source Collection,
named for the resolved field set they share:
`resolve_<source_collection>_metadata(...)`.

Input is whatever raw metadata unit the provider exposes for one Analysis (free
text, a parsed API record, ...); shape is provider-specific and not part of this
contract. Output is always a single resolved record with these fields:

| Field | Required | Description |
|---|---:|---|
| `resolution_status` | Yes | `resolved` or `unresolved`. Never a silent default — an Analysis whose metadata can't be established gets an explicit `unresolved` record, not a defaulted value that looks plausible. |
| `resolution_notes` | No | Free-text reason when `resolution_status = unresolved`. |
| `stored_effect_scale` | No | Same controlled vocabulary as `analyses.tsv`: `sd`, `log_or`, or `log_hazard`. `NA` when `resolution_status = unresolved`. |
| `sample_size_kind` | No | Same controlled vocabulary as `analyses.tsv`: `total`, `case_control`, `effective`, or `variant_level`. `NA` when `resolution_status = unresolved`. |
| `sample_size` | No | Scalar study N. `NA` when `resolution_status = unresolved`. |
| `n_cases` | No | Case (or event) count. `NA` when not applicable (`sample_size_kind != case_control`) or unresolved. |
| `n_controls` | No | Control (or non-event) count. `NA` when not applicable or unresolved. |

A caller (a `derive` stage, or a curation script such as `ebi-studies.r`) may
adapt this generic record onto its own column names, but the resolver itself
must not know which downstream shape it feeds — this is what lets `derive` stay
agnostic to which provider it is talking to.

These implementations exist:

- `src/manifest_generation/providers/gwas_catalog/gwas_catalog_ssf.R`
  (`resolve_gwas_catalog_ssf_metadata()`) resolves GWAS Catalog's free-text
  "INITIAL SAMPLE SIZE" study field: a study whose parsed components include any
  `cases`/`controls` counts resolves as `case_control` with
  `stored_effect_scale = log_or`; otherwise it resolves as `total` with
  `stored_effect_scale = sd`; a field with no parseable numeric component
  resolves as `unresolved`.
- `src/manifest_generation/providers/ukb_b/provider_metadata.py`
  (`resolve_record()`, issue #219), for the `opengwas-gwas-vcf` Source
  Collection, and the adapter that writes its Source Metadata Table (#289). It
  resolves a study's `ncase`/`ncontrol`/`sample_size` from the OpenGWAS
  "gwasinfo" record -- the provider JSON sidecar ukb-b ships beside each VCF,
  since the stored API token expired -- rather than the source GWAS-VCF file's
  `##SAMPLE` header, which is not authoritative. A usable `ncase`/`ncontrol`
  pair resolves `sample_size_kind` as `case_control`; otherwise a usable
  `sample_size` resolves it as `total`; a record with neither resolves as
  `unresolved`. `stored_effect_scale` primarily follows the record's `units`
  field (`SD` -> `sd`, `log odds`/`logOR` -> `log_or`, a hazard-ratio unit ->
  `log_hazard`), falling back to `log_or`/`sd` from `ncase`/`ncontrol` presence
  only when `units` is absent or unrecognised (issue #50: the `ukb-b` batch
  reports every trait on the SD scale, so inferring scale from
  case/control-count presence alone is wrong for that batch). The R resolver
  that held this contract (`lib/metadata_resolvers/opengwas_api.R`) retired with
  ukb-b's R path (#289).
- `src/manifest_generation/providers/finngen/source_metadata_adapter.py`
  (issue #288, `docs/spec/source-connectors.md`), FinnGen's endpoint manifest,
  for the `finngen-r13` Source Collection. It keeps the classification the
  collection's retired R resolver applied: binary endpoint rows carry
  `num_cases` and `num_controls` and are `case-control`; FinnGen encodes its
  inverse-rank-normalised quantitative endpoints with
  `category = Quantitative endpoints`, the total N in `num_cases`, and
  `num_controls = 0`, and those rows are `quantitative` without
  misrepresenting that total as a case count. It refuses an endpoint it cannot
  describe honestly rather than leaving it `unresolved`; the release config's
  method tiers turn `study_design` into
  `stored_effect_scale`/`sample_size_kind`.

### Trait ontology mapping

**Manifest Generation's shared step (#286, ADR 0036 step 5).** The Python
pipeline maps every Analysis in
`src/manifest_generation/trait_ontology_mapping.py`, after the resolver records
are verified. It reads the source term from the Source Metadata Table's
`source_trait_ontology_id`/`source_trait_ontology_label` (GWAS Catalog's
`MAPPED_TRAIT_URI`/`MAPPED_TRAIT`) and the Source Trait Label. Precedence and
methods are those below:
- a source term is kept as `source_provided`;
- otherwise an exact match of the trimmed, lower-cased Source Trait Label is
  `canonical_table_lookup`;
- otherwise the Analysis is `unmapped`.

A source term is normalised to CURIEs term by term:

| Source form | CURIE |
|---|---|
| `http://www.ebi.ac.uk/efo/EFO_0004839` | `EFO:0004839` |
| `http://purl.obolibrary.org/obo/MONDO_0005148` (any `NS_local`) | `MONDO:0005148` |
| `http://www.orpha.net/ORDO/Orphanet_101960` | `Orphanet:101960` |
| a CURIE | unchanged |

Any other form is refused, naming the Analysis and the term: the run fails
rather than emitting a URI or a guess. A comma-separated source list stays a
list, its CURIEs joined by `", "` in the source's order, and the source label is
kept verbatim (see `trait_ontology_id` above).

A source term is rejected using `ogstores.bundle`'s #141 guards when:
- any term is gene- or protein-shaped, checked both before and after
  normalisation, so a PURL `HGNC_1234` is caught as `HGNC:1234`;
- or its label, taken whole, is an identifier-authority name.

A rejected term falls through to the table, and the rejection and its reason
are recorded. A source term with no label is kept as `source_provided`, and
the run counts how many there are.

The table is read from `resources/reference-resources/canonical-trait-mapping-efo/`,
a directory named explicitly: no network is involved. Its `resource.yaml`
`location` is resolved against that directory: the declared file must be in
the resource's own directory, and a declared `location_kind` must be
`tracked_file`. A malformed curated row fails the load, and the refusal lists
up to twenty problems and counts the rest:
- a blank lookup value;
- a non-CURIE term;
- a gene-shaped term or an authority-name label;
- a label listed twice.

The table's identity, the method counts, the count of source terms without a
label, and the rejected source terms are recorded in `validation.yaml`'s
`trait_ontology_mapping` block.

The lookup lives in this registry rather than in OpenGWASDB
[ADR 0021](adr/0021-trait-ontology-mapping-lookup-lives-in-registry.md).
A source-provided term is kept even when the ontology has deprecated it, and is
recorded as `source_provided`; a plausible-looking invented replacement would be
worse than the genuine obsolete term.

### Reference Resource declaration

Each item in a generator config's `reference_resources` list describes one
auxiliary build-time resource (see [ADR 0011](adr/0011-reference-resources-are-build-resources.md)).
The canonical form of a declaration is a `resource.yaml` under
`resources/reference-resources/<resource-id>/`; a generator config may repeat
the fields it needs inline. A reference-AF resource used for effect-scale
validation should declare at least:

| Field | Required | Description |
|---|---:|---|
| `resource_id` | Yes | Stable ID for this Reference Resource, referenced from `effect_scale_validation.reference_resources` or `ancestry_assignment.reference_resource_id`. |
| `kind` | Yes | `reference_af` for single-ancestry allele-frequency lookup resources used by effect-scale validation; `ancestry_mixture` for multi-ancestry mixture-frequency resources used by AF-based ancestry assignment (issue #23); `qc_panel` for the fixed QC variant panel unconditionally retained regardless of significance (issue #28/#29); `trait_ontology_mapping` for a curated trait-label-to-ontology-term lookup; `hybrid_dense_panel` for a Hybrid release's Dense Component reference panel; `variant_list` for a variant list (normalised CPRAs for 0.4.0 Stores) consumed as an Indexed Variant Subset build input (`hapmap3-hg38`, epic #214); other kinds (for example LD panels) may reuse the same declaration shape. |
| `ancestry` | Yes for `reference_af` | Ancestry/population label the resource represents, matching the controlled `assigned_ancestry` vocabulary. For `ancestry_mixture` resources, which cover multiple super-populations at once, use `ancestry: multi` and list the covered super-populations in `super_populations` instead. Not applicable for `trait_ontology_mapping`. |
| `super_populations` | Yes for `ancestry_mixture` | List of super-population labels the mixture reference can assign to (for example `AFR, AMR, EAS, EUR, MID, NAF, SAS`). |
| `genome_build` | Yes, except `trait_ontology_mapping` | Genome build of the resource's coordinates. Not applicable for `trait_ontology_mapping`, which has no genomic coordinates. |
| `variant_id_convention` | Yes, except `trait_ontology_mapping` | Variant identifier/allele convention used by the resource, for example `chr:pos_ref_alt`, or `chr:pos:A1:A2 (A1 = min(allele1, allele2))` for the canonical ALID convention `opengwasdb.ancestry` uses. |
| `allele_columns` | No | Column-name mapping the resource uses for effect/other allele and frequency, for example `{effect: EA, other: OA, freq: EAF}`. |
| `location` | Yes | External path or URI for the resource, outside this repository — except `kind: qc_panel` and `kind: trait_ontology_mapping`, both small enough to track directly in this repository, so `location` is a repo-relative path instead. |
| `location_kind` | No | How to interpret `location`, for example `external_directory`, `external_file`, or `tracked_file` for a small resource tracked directly in this repository. |
| `row_count` | Yes for `variant_list` | Number of variant rows the resource contains. Verification fails on a mismatch, so a truncated or appended list cannot pass as the declared one. |
| `checksums` | Yes for `variant_list` | The exact bytes the resource was accepted at: `cpra_sha256` and `cpra_bytes` for the maintained list, plus `source_md5`/`source_sha256` for the upstream source snapshot. The consumer hashes the same bytes (`opengwasdb build-indexed-subset` records the list's SHA-256 in the subset metadata), so this is the identity a reviewer compares against. |
| `source` | Yes for `variant_list` | Upstream provenance of the list: source name, file, download URL, snapshot path, size and columns. |
| `derivation` | Yes for `variant_list` | How the maintained list was derived from the source (script, method, and the dbSNP table's and Byte Genome's identities) and the `counts` that reconcile it: `source_rsids`, `named`, and one count per drop reason (`absent_from_dbsnp`, `off_primary_contigs`, `several_cpras`, `allele_disagreement`); `subcounts` explain without balancing. Named plus the drops must equal `source_rsids` and `named` must equal `row_count`; verification refuses otherwise. |
| `ld_ids` | Yes for `ld_panel` | Map from each declared ancestry to the panel's `OGL-` id in `ld-resources.tsv` (ADR 0042), one entry per ancestry in `ancestry` and no other. A multi-ancestry panel is one row per ancestry. |
| `ld` | For `ld_panel` | `representation`, `block_file`, `components_cumvar_target`, and the panel's measured `n_variants`, `n_blocks` and `bytes`: per ancestry for a multi-ancestry panel, one value for a single-ancestry one. A count not declared is left out, and the index shows an empty cell. Measured on the host by `tools/ld-panel/measure_panel.py`. |
| `used_for`, `licence`, `index_notes` | Yes, except `index_notes`, for `ld_panel` | What the panel is used for (the calibration control's role is here, not in `status`), its data licence (`to confirm` while undecided), and a short note for the index. |
| `fine_group_map` | Yes for `ancestry_mixture` | External path to the fine-ancestry-group -> super-population map (one row per fine group in the resource) used to aggregate a fitted mixture to super-population composition. |

Reference-AF and ancestry-mixture resources are recorded here for provenance;
the resource data itself lives under the configured artifact root or another
external location, never inside this repository (ADR 0015). A `kind: variant_list`
resource is the same shape for an Indexed Variant Subset build input: the
`hapmap3-hg38` declaration records the CPRA list's `row_count` and
byte checksums, its LDSC source checksum and snapshot, and the rsid
reconciliation through dbSNP 157 (stores #607), and `tools/reference-resources/hapmap3-hg38/verify_hm3_resource.py`
is the executable check of all of them.

### Indexed Variant Subset defaults

Every future Dense and Hybrid Store Release declares the maintained `hm3`
Indexed Variant Subset by default (stores #210, epic #214); a Ragged-only release
does not. The pipeline resolves that declaration through
`src/manifest_generation/indexed_subsets.py`, which reads the one maintained
`hapmap3-hg38` Reference Resource, so no writer copies the list path, assembly
or checksum. The default is not a requirement:

| Field | Required | Description |
|---|---:|---|
| `indexed_subsets` | No | A Dense or Hybrid release that omits the key gets the default `hm3` declaration. An explicit `[]` is a deliberate opt-out and must be paired with `indexed_subsets_opt_out`. A non-empty list overrides the default verbatim (validated by `bundle.check()`). A Ragged release may not declare one. |
| `indexed_subsets_opt_out` | Yes when `indexed_subsets: []` | The written reason a Dense or Hybrid release omits the default. The generator records it in `release.yaml` notes so the omission is reviewable; an empty list with no reason, a null value, or a malformed entry is a generator error rather than a silent omission. |

The resolved declaration is written to `build.yaml` in the shape documented under
[`build.yaml`](#indexed-variant-subset-declarations). Because a subset-declaring
release needs an `opengwasdb` providing `build-indexed-subset`, the release
entry point probes for it and refuses a missing capability before any write; the
repository's pinned current-format runtime provides it (stores#218). See
`src/ogstores/resources.py`, `src/ogstores/runtime.py` and
[the release runtime](../runtime.md).

### Quality Check configuration

A generator config's optional top-level `quality_checks` block overrides a
Quality Check's shared default threshold for one release (#285):

```yaml
quality_checks:
  build_eligible_rows: 1000   # exclude an Analysis with fewer build-eligible rows
```

Each key names a registered check that has a threshold; its value is parsed by
that check (`build_eligible_rows` takes a whole number of rows of at least 1).
An unknown name, a check with no threshold (one that tests a status), or a value
the check refuses is a config error. A check's kind is part of its declaration
and cannot be overridden.

Thresholds are recorded twice. `validation.yaml` `quality_checks.<check>`
carries the effective and default thresholds and whether this release
overrode it. The resolution receipt's contract always carries a
`quality_checks` entry holding the effective thresholds, defaults included, and
the release's overrides, so changing an override or a shared default makes the
receipt stale and `verify`/`emit` refuse it until resolution is re-run. A
receipt written before #285 has no such entry and is stale for the same reason.

### Effect-scale validation configuration

A generator config's `effect_scale_validation` block configures the reference-AF
effect-scale validation stage (issue #16) for one release:

| Field | Required | Description |
|---|---:|---|
| `enabled` | Yes | Whether this release opts into empirical effect-scale validation. |
| `reference_resources` | Yes when enabled | List of `{ancestry, resource_id}` pairs mapping an assigned ancestry to a declared Reference Resource `resource_id`. An ancestry without an entry here produces an explicit `skipped` sidecar row rather than silently omitting evidence. |
| `maf_min` / `maf_max` | Yes when enabled | Reference-MAF bounds a variant must fall within to be used for implied-SD estimation. |
| `min_overlap_variants` | Yes when enabled | Minimum number of safely aligned, in-bounds variants required before an Analysis is scored rather than skipped as `low_overlap`. |
| `sd_tolerance` | Yes when enabled | Maximum `abs(median implied SD - 1)` for a declared-standardised Analysis to pass. |
| `warning_multiplier` | Yes when enabled | Multiplier applied to `sd_tolerance` defining the boundary between a `warning` and a `failed` scale-inconsistency status. |
| `dispersion_max` | Yes when enabled | Maximum robust dispersion (median absolute deviation over median implied SD) before the result is downgraded to `warning` regardless of the central estimate. |

A generator config may set defaults for these values and override them per
release, per the source's molecular or population-scale GWAS tolerances. When
the block is absent or `enabled: false`, the release has not opted into
empirical effect-scale validation, and `validation.yaml`
`checks.effect_scale`/`checks.sd_estimation` should read `not_run` rather than
imply a pass.

### Ancestry assignment configuration

A generator config's `ancestry_assignment` block configures the AF-based
ancestry assignment stage (issue #23) for one release. Unlike
`effect_scale_validation` (which maps one Reference Resource per assigned
ancestry, since each reference-AF panel is single-ancestry), a single
ancestry-mixture Reference Resource covers every super-population at once, so
this block references exactly one Reference Resource rather than an
ancestry-keyed list:

| Field | Required | Description |
|---|---:|---|
| `enabled` | Yes | Whether this release opts into AF-based ancestry assignment. |
| `reference_resource_id` | Yes when enabled | `resource_id` of the declared `kind: ancestry_mixture` Reference Resource to fit against. |
| `maf_floor` | No | Minimum reference-wide MAF for a variant to be used in the mixture fit; defaults to `0.01`. Lower for tiny fixture panels where all variants are informative. |
| `gates.tau` | Yes when enabled | Minimum dominant super-population proportion required to admit an assignment. |
| `gates.delta` | Yes when enabled | Minimum margin of the dominant super-population's proportion over the runner-up. |
| `gates.n_min` | Yes when enabled | Minimum number of allele-frequency sites overlapping the reference required before fitting. Ragged/sparse releases (signal-derived regions only, not a full-genome scan) typically need a much lower `n_min` than a dense, full-GWAS release. |
| `gates.residual_max` | Yes when enabled | Maximum NNLS mixture-fit residual before the assignment is gated out as unreliable. |

Only Analyses with usable source allele frequencies attempt AF-based
assignment; Analyses without usable source AF keep
`ancestry_assignment_method: source_trusted_no_af` untouched, per issue #11's
settled trust-vs-validate policy. When an assignment is attempted but fails a
gate, `ancestry_assignment_method` becomes `unassigned` (not left at its
prior value), because the prior value would otherwise misleadingly imply
validation was never attempted.

### QC panel configuration

The shared pipeline keeps the QC panel in every region-filtered file: a release
config's `region_policy.qc_panel_resource_id` names it, and acquisition records
the panel's identity in each file's lineage (#300,
[release config](spec/release-config.md#region_policy)). The R generators'
`filter.qc_panel` block, described below for the bundles they emitted, retired
with them.

A generator config's `filter.qc_panel` block configured unconditional retention
of the fixed QC variant panel (issue #28/#29/#30) for one release. Unlike the
signal-driven sparse regions (`cis`/`significant_trans`/`suggestive_trans`), the
QC panel is retained regardless of an Analysis's `p_value` distribution, so
ancestry assignment and reference-AF effect-scale validation have a stable
variant backbone even for Analyses with few or no genome-wide-significant hits:

| Field | Required | Description |
|---|---:|---|
| `enabled` | Yes | Whether this release retains the QC panel in every Analysis's filtered file. |
| `resource_id` | Yes when enabled | `resource_id` of the declared `kind: qc_panel` Reference Resource to retain (see "Reference Resource declaration"). |

QC-panel retention is purely additive: a release that does not configure
`filter.qc_panel` behaves exactly as before, and enabling it for
one release never changes another's filtered output. Retained QC-panel rows
are recorded in the sparse-region sidecar with `region_kind: qc_panel` (one
row per chromosome the panel actually matched in that Analysis's source file,
spanning the matched positions), distinct from the signal-driven region
kinds, and `sidecars/filter_summary.tsv` gets a `qc_panel_rows` count per
Analysis (`0` for releases that do not configure a panel).

Effect-scale validation (issue #16) and ancestry assignment (issue #23/#25)
deliberately do not distinguish QC-panel rows from signal-driven rows when
choosing which retained variants to use for AF/SD computations — both
continue to consume every retained row with usable allele-frequency data
uniformly. Retaining the QC panel already directly grows that pool for
low-power Analyses; preferring QC-panel rows exclusively would need to
discard perfectly good signal-driven rows for well-powered Analyses, for no
demonstrated ascertainment benefit. This can be revisited if evidence of an
ascertainment problem emerges, but is not assumed by default.

## Acceptance rule of thumb

A release bundle is acceptable when `analyses.tsv` is enough for OpenGWASDB to
build the intended store, `release.yaml` and `build.yaml` are enough to explain
what the store is and how to rebuild it, and sidecars are enough to audit any
non-obvious derived metadata without blocking low-effort source ingestion. Run
`pixi run bundle-check` to confirm it.
