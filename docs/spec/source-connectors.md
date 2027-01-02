# Source connectors and freeze

How a Source Collection's connector files become a frozen Source Inventory.

Governed by [ADR 0036](../adr/0036-manifest-generation-is-one-pipeline-fed-by-source-connectors.md):
a source plugs into Manifest Generation through files, never through code the
pipeline calls. This specification covers the two connector files that meet at
**freeze** -- the **Source Metadata Table** (what the collection intends) and
the **Acquisition Manifest** (what acquisition produced) -- the **Selection** a
release config declares, and the frozen Source Inventory freeze writes (#283).
The release config is specified in [release-config.md](release-config.md)
(#287). How a collection's files are read -- the Source Reader Capability and
the Column Map -- is [Reading the source files](#reading-the-source-files) (#292).

| Contract | Owner |
|---|---|
| Source Metadata Table | `src/manifest_generation/source_metadata_table.py` |
| Acquisition Manifest | `src/manifest_generation/acquisition_manifest.py` |
| Connector file shape (reader, writer, errors) | `src/manifest_generation/connector_tsv.py` |
| Selection | `src/manifest_generation/selection.py` |
| Freeze and the frozen Source Inventory | `src/manifest_generation/freeze.py` |
| Inventory columns and readiness vocabulary | `src/manifest_generation/source_inventory.py`, documented in [`resources/inventories/README.md`](../../resources/inventories/README.md) |

## Reading the source files

Each Analysis's `source_file` is read by an OpenGWASDB Source Reader Capability
(`source_reader_capability`). A tabular collection with no dedicated reader is
read through `opengwasdb.column-map` and a **Column Map**, a TOML file naming
which provider column supplies each field (opengwasdb ADR 0063). The release
config names the map ([`column_map`](release-config.md#column_map)), and the
resolver and each build command take it as `--column-map PATH|NAME`: a file
path, or the name of a built-in map. A source on another genome build is
passed `--chain-file`, the declared liftover chain
([`ancestry_assignment`](release-config.md#reference-resources)). The binding,
the commands that take the flag and the checksum contract are in the
[release metadata schema](../release-metadata-schema.md#column-map-binding).

## Connector files

Both connector files are machine-written, tab-separated, UTF-8, with a header
row and no quoting. They share one reader and one writer:

- an unknown column, a missing required column, or a column named twice is
  refused, by the reader and by the writer alike;
- a ragged row, a value padded with whitespace and an empty file are refused,
  never trimmed or skipped;
- values are carried verbatim;
- one refusal names every problem found, up to twenty.

Every refusal is a `FreezeError` (an `InventoryError`), with one subclass per
input: `SourceMetadataTableError`, `AcquisitionManifestError`,
`SelectionError`, and `ReconciliationError` for freeze's own checks.

## Source Metadata Table

One row per intended Analysis, in one canonical set of columns whatever the
Source Provider, written by the collection's metadata adapter. Its rows are the
intended membership. Only `source_analysis_id` is required; every other column
may be absent from the header, and a blank cell means the source supplied no
value -- never zero and never a default.

| Column | Required | Vocabulary or form | Description |
|---|---:|---|---|
| `source_analysis_id` | Yes | unique | Source Analysis ID: the upstream accession (`GCST…`). Becomes the Source Inventory's `analysis_id`. |
| `source_trait_label` | No | text | Source Trait Label, verbatim. Becomes the inventory's `trait`. Blank when the source supplies none (one GWAS Catalog study does). |
| `source_trait_id` | No | text | Source Trait ID, when the source has one (a FinnGen phenocode). |
| `source_trait_ontology_id` | No | text | The source's own ontology term(s) for the Trait, verbatim: a CURIE, a URI, or a comma-separated list. Normalising it is Trait Ontology Mapping's job (#286). |
| `source_trait_ontology_label` | No | text | The source's label for that term. Refused without `source_trait_ontology_id`. |
| `source_ancestry_label` | No | text | Source Ancestry Label, verbatim provenance (`European`, `Multiple/Mixed`). Never Assigned Ancestry. |
| `source_superpopulation` | No | `ogstores.bundle.SUPERPOPULATIONS`: `AFR` `AMR` `EAS` `EUR` `MID` `NAF` `SAS` | The super-population the source declares, or its label's translation through the tracked `source_label_map.tsv`. Blank for a label `source_label_imprecise.tsv` lists as deliberately imprecise. A Selection may name it; it never sets Assigned Ancestry. |
| `study_design` | No | `quantitative`, `case-control` | The trait type. The release config keys its method tiers by it (`defaults.by_study_design`), and the inventory carries it. |
| `declared_effect_scale` | No | OpenGWASDB `StoredEffectScale`: `sd`, `log_or`, `log_hazard` | An effect scale the source declares. Blank when it declares none: the release's method tier decides. |
| `sample_size` | No | non-negative decimal | Source total sample size. Becomes the inventory's `sample_size`. |
| `n_cases`, `n_controls` | No | non-negative decimal | Case and control counts. Refused unless `study_design` is `case-control`: a zero count where counts do not apply is the absence-vs-zero confusion `bundle.check()` refuses (#133). |
| `source_genome_build` | No | `GRCh37`, `GRCh38` | Genome build of the source coordinates, when the source states it per Analysis, in the spelling every Release Bundle's `source_genome_build` uses. A collection-wide build is the release config's default instead. Preflight checks it against that default; no shared code reads a per-Analysis sidecar to find a build (#347). |
| `genotyping_technology` | No | text; `;`-joined, in source order | The genotyping technologies the source records for the Analysis (`Genome-wide genotyping array;Exome genotyping array`), blank when it records none. A fact, not an exemption flag: which technologies are exempt from the MAF floor is release policy (`release_policy.maf_filter_exempt_genotyping_technologies`, [release config](release-config.md)), and a blank column is never an exemption (#176, #347). A technology containing `;` is refused by the adapter that would write it. |
| `publication_pmid` | No | positive integer | Publication Metadata. Becomes the inventory's `publication_pmid`. |
| `publication_doi`, `first_author`, `consortium` | No | text | Publication Metadata. |
| `license` | No | text | Source License, when the source states it per Analysis. A collection-wide licence is the release config's default instead. |
| `store_key` | No | text | A provider-side curation's proposed Store grouping (GWAS Catalog: `ebi-studies.r`'s `store_key`). Present so a Selection can name it. |
| `analysis_id` | No | unique | The Store's Analysis ID, when it is not the source's (#288). Becomes `analyses.tsv`'s `analysis_id` and the id the sidecars name; blank means `source_analysis_id`. Resolution, the resolver manifest and the Resolution Records are always keyed by `source_analysis_id`, so declaring this renames nothing the resolver reads. A Source Collection whose ids are namespaced because a bare source id is not unique across sources declares its namespace here (FinnGen: `finngen-r13-<phenocode>`). Uniqueness is the *effective* id -- the declared value, else `source_analysis_id` -- so a declared value that collides with another row's source id is refused too; `bundle.check()` would refuse the bundle they render. |
| `analysis_group_id` | No | text | The Analysis's Store grouping (`analyses.tsv`'s `analysis_group_id`), when it is per Analysis (#288). Blank means the release config's collection-wide `defaults.analysis_group_id`. FinnGen groups by its provider manifest's `category`. |
| `target_assay_id` | No | text | Target annotation for an Analysis of one molecular target: the assay identifier (Sun 2018: the SomaScan SeqId, `5227-60`). |
| `target_symbol` | No | text | The target's gene symbol (`PDK1`). |
| `target_ensembl_gene_id` | No | `ENSG` + 11 digits, optional `.version` | The target's Ensembl gene. |
| `target_chromosome`, `target_start`, `target_end` | No | `1`–`22`, `X`, `Y`, `MT`; positive integers, start ≤ end | The target gene's span on the source build. All three or none. A cis region policy keeps a flank around it ([release config](release-config.md#region_policy)). |
| `target_mhc` | No | `true`, `false` | Whether the target gene overlaps the MHC (chr6:25–34 Mb). |
| `target_is_aggregate` | No | `true`, `false` | `true` for an aggregate assay that measures several targets at once (a SomaScan SeqId for a protein family): its Analysis Label is `target_assay_id`, which it then needs, never one member gene; the symbol, gene and span are those its coordinates map to. |
| `target_resolution_method` | No | text | How the target was resolved (`somascan_db_seqid`, `somascan_db_gene_name`, `ensembl_hgnc_symbol`). |
| `target_rows` | No | positive integer | How many target-table rows the target was resolved from. |
| `tissue`, `context` | No | text | The measured tissue and assay context (`plasma`, `SomaScan`), as in `analyses.tsv`. |
| `source_probe_id` | No | text | The `.epi` probe an Analysis reads in a BESD file set (eQTLGen: the Ensembl gene). Required by the resolver for a BESD source and refused for any other. Resolution is keyed by `source_analysis_id`, never inferred from it. |

The target columns are annotation, never a Trait Ontology Mapping: a gene is
not the Trait (issue #141). They render into `analyses.tsv` (`trait_chr` and
`trait_bp` from the span's chromosome and start, `mhc`,
`target_resolution_method`, `n_target_rows`, and the Analysis Label: the
`target_symbol` of a single target, the `target_assay_id` of an aggregate) and
into `sidecars/analysis_targets.tsv`, one row per targeted Analysis (#300).

The two Store-identity columns are the only ones that do not reach the frozen
Source Inventory: the inventory, the resolver manifest and the Resolution
Records are keyed by `source_analysis_id`, and the bundle's `analyses.tsv` and
its sidecars report the declared identity instead (#288). Both are optional,
so a collection that declares neither keeps the pipeline's defaults.

### The GWAS Catalog adapter

`src/manifest_generation/providers/gwas_catalog/source_metadata_adapter.py`
converts `src/manifest_generation/providers/gwas_catalog/ebi-studies.r`'s candidate table, unchanged, and
loads the result back through the canonical loader; a table it refuses is
removed.

| Candidate column | Canonical column |
|---|---|
| `STUDY.ACCESSION` | `source_analysis_id` |
| `DISEASE.TRAIT` | `source_trait_label` |
| `MAPPED_TRAIT_URI`, `MAPPED_TRAIT` | `source_trait_ontology_id`, `source_trait_ontology_label` |
| `ancestry_group` | `source_ancestry_label`, and its `source_label_map.tsv` translation as `source_superpopulation` |
| `study_design`, `sample_size` | the same |
| `n_cases`, `n_controls` | the same for `case-control`; see below for `quantitative` |
| `PUBMED.ID`, `FIRST.AUTHOR` | `publication_pmid`, `first_author` |
| `store_key` | `store_key` |
| the Analysis's `-meta.yaml` `genotyping_technology` | `genotyping_technology` |
| the Analysis's `-meta.yaml` `genome_assembly` | `source_genome_build` |

Its translations, and only these:

- **The metadata sidecar is read here and nowhere else (#347).** With
  `--acquisition-manifest`, each Analysis acquisition marked ready that has a
  `sidecar_location` contributes its sidecar's `genotyping_technology` (a list
  or one string, `;`-joined in the sidecar's order, blank when it records none)
  and `genome_assembly` (blank when it declares none). A recorded sidecar that
  is missing, unparseable, not a YAML mapping or has a malformed field is
  refused by name: an unreadable sidecar must not read as "no technology",
  which the MAF exemption treats as not exempt. Without the option both columns
  are blank. The shared pipeline then reads only the canonical columns:
  `candidate_workflow` takes the MAF exemption and the `not_maf_filtered`
  detail's technologies from `genotyping_technology`, and preflight checks
  `source_genome_build` against the release default, opening no sidecar.

- **Missing values.** `ebi-studies.r` writes with `data.table::fwrite`'s
  default `na = ""`, so an R `NA` is an empty field and an empty string is
  `""`; both read as empty, the only missing value. A literal `NA` or `nan` is
  carried, and the canonical loader refuses it where a number is due.
- **Quantitative case counts.** The candidate table writes `0`/`0` for a
  resolved quantitative study. Those become blank, because a zero count is a
  real count (#133). A non-zero count on a quantitative study, or any count on
  an Analysis with no `study_design`, is refused.
- **Padding** is trimmed with `str.strip`, as the candidate-table freeze
  trimmed it: a few GWAS Catalog trait labels carry trailing non-breaking
  spaces.
- **Super-population** (`source_ancestry.load_source_label_translation`). A
  label `source_label_map.tsv` lists becomes its code. A label
  `source_label_imprecise.tsv` lists -- `Multiple/Mixed`, `NR/Unknown`,
  `Other`, `Asian (unspecified)`, `META`, each with its reason -- leaves
  `source_superpopulation` blank on purpose. Any other label is refused by
  name, so a new or misspelt label is never silently blank: map it, or list it
  as imprecise with a reason. Both files live in the
  `ukb-ancestry-mixture-hg38` Reference Resource.
- **Collection-wide facts** -- the GRCh38 build of EBI's harmonised files and
  the EBI GWAS Catalog terms of use -- are not written; the release config's
  defaults supply them (#287).

Example (abridged):

```text
source_analysis_id  source_trait_label  source_ancestry_label  source_superpopulation  study_design  sample_size  n_cases  n_controls  publication_pmid  store_key
GCST000028          Type 2 diabetes     European               EUR                     case-control  2931         1464     1467        17463246          hybrid__European
GCST90006908        Anti-human herpes…  European               EUR                     quantitative  8735                             33204752          hybrid__European
```

### The dbGaP MVP adapter

`src/manifest_generation/providers/dbgap/mvp/source_metadata_adapter.py`
joins the acquisition's Analysis/candidate binding (`mapping.tsv`) with the
deposit's own `*.dbGaP.metadata.txt`, and writes the canonical table. dbGaP is
a host, not one collection (ADR 0036), so this adapter is the MVP Source
Collection's; a later dataset shares only `providers/dbgap/metadata.py`.

| Deposit or mapping value | Canonical column |
|---|---|
| `analysis_id` | `source_analysis_id` |
| `Analyzed variable` | `source_trait_label` |
| `dbgap_trait_code` | `source_trait_id` |
| member ancestry (`EUR`, `AFR`, `AMR`, `EAS`, `META`) | `source_ancestry_label`: `European`, `African`, `Hispanic or Latin American`, `East Asian`, `META` |
| that label through `source_label_map.tsv`, or blank for `META` | `source_superpopulation` |
| `Phenotypic trait type` | `study_design` |
| `Sample size` | `sample_size`, and `n_cases`/`n_controls` for a case-control study only |
| the post-split bucket | `store_key`: `dense__pmid-39024449__European`, `__African`, `__Hispanic-or-Latin-American`, `__East-Asian`, `__Multi-ancestry` |
| the deposit's coordinates | `source_genome_build`: `GRCh38` on every row, so the canonical build check covers this source (#347) |

`META` is deliberately imprecise: the cross-ancestry bucket has no single
super-population, so its `source_superpopulation` is blank and it never maps
to one. The adapter writes the post-split `store_key` rather than the legacy
candidate key that folded META into the European bucket, so five Selections
can each name one bucket on a canonical column.

Counts are validated by study design and absence is never a zero (#290 review):
a case-control Analysis must record both counts in the deposit and in the
mapping, and the two must agree; a quantitative Analysis must record neither,
and a non-zero count there is refused. A count the deposit does not record is
absent -- `n_cases`/`n_controls` stay blank -- never written as `0`. Every other
deposit value that disagrees with the mapping is refused, and so is an unknown
ancestry in a member name, as the GWAS Catalog adapter does (#133, #290).

### SomaScan target annotation

`src/manifest_generation/providers/gwas_catalog/somascan_targets.py` adds
target annotation to the GWAS Catalog's table for a SomaScan pQTL collection
(#300). It writes the table's rows for the Analyses the tracked target table
(`resources/reference-resources/somascan/sun-2018-analysis-targets.tsv`)
names, with their target columns: `target_assay_id`, the source's own SeqId;
the gene and span when the mapped rows name one gene, none when they name
several (a complex such as AMP kinase) or none; `target_mhc`;
`target_is_aggregate` when SomaLogic's `somascan-targets.tsv` flags the assay
(`somascan_is_multiple`) or the trait label lists several member symbols;
`target_resolution_method`; and `target_rows`, the mapped rows counted.

### The FinnGen adapter

`src/manifest_generation/providers/finngen/source_metadata_adapter.py` converts
FinnGen's published `finngen_R13_manifest.tsv` -- one row per endpoint, with
`phenocode`, `phenotype`, `category`, `num_cases`, `num_controls` -- into the
canonical table (#288). Its classification is the retired R metadata
resolver's, and it keeps it exactly:

| Provider column | Canonical column |
|---|---|
| `phenocode` | `source_analysis_id`, and `source_trait_id` |
| `phenocode` | `analysis_id`, as `finngen-r13-<phenocode>` |
| `category` | `analysis_group_id` |
| `phenotype` | `source_trait_label` |
| `category`, `num_cases`, `num_controls` | `study_design`, `sample_size`, `n_cases`, `n_controls` |
| -- (`Finnish` for every endpoint) | `source_ancestry_label`, and its `source_label_map.tsv` translation as `source_superpopulation` |

Its translations, and only these:

- **Endpoint classification.** `category` equal to `Quantitative endpoints`
  (trimmed, case-insensitively) is a `quantitative` endpoint whose total
  `sample_size` is `num_cases`; the inverse-rank-normalised traits are
  standardised over the whole cohort, so any `num_controls` upstream reports on
  such a row is not a case count and is not carried. Any other category with a
  positive `num_cases` and a positive `num_controls` is `case-control`, with
  both counts and their sum as `sample_size`. Anything else -- a quantitative
  endpoint with no positive `num_cases`, any other endpoint without both
  positive counts, a non-numeric count -- is refused by phenocode, so an
  endpoint the manifest cannot describe honestly fails the adapter rather than
  shrinking the release.
- **No declared effect scale.** The provider manifest has none, so the release
  config's `defaults.by_study_design` tiers decide `stored_effect_scale`, and
  the quantitative tier says `declared_standardised` for the IRN traits.
- **Collection-wide facts** -- the GRCh38 build, the FinnGen public-data
  licence and the FinnGen consortium -- are not written; the release config's
  defaults supply them (#287).
- **Padding** is trimmed, as the GWAS Catalog adapter trims it.
- **The Source Ancestry Label** `Finnish` is carried verbatim and translated
  through the tracked map, so `source_superpopulation` is `EUR`; a map without
  that label refuses it by name rather than leaving the cell blank.

Example:

```text
source_analysis_id  source_trait_label                    source_trait_id     source_ancestry_label  source_superpopulation  study_design    sample_size  n_cases  n_controls
BMI_IRN             Body mass index, inverse-rank norm…   BMI_IRN             Finnish                EUR                     quantitative    362216
AB1_ACTINOMYCOSIS   Actinomycosis                         AB1_ACTINOMYCOSIS   Finnish                EUR                     case-control    433889       132      433757
```

### The ukb-b adapter

`src/manifest_generation/providers/ukb_b/source_metadata_adapter.py` converts
ukb-b into the canonical table (#289) from two inputs, because ukb-b publishes
neither a manifest this host can read nor a live API: the registry's **declared
selection**
(`resources/inventories/ukb-b-restored-2026-10-11.declared-selection.tsv`,
2,514 Analyses, whose `inclusion_reason` cites the OpenGWAS IGD
`data/ukb-b/manifest.tsv`) and the **provider JSON sidecar** beside each VCF
(`<id>.json`), which holds the study-level fields OpenGWAS's
`POST /api/gwasinfo` served before the stored token expired on 2026-08-21.

The declared selection is the intent: every declared Analysis must have a
provider JSON, and no other Analysis is written. The JSON resolution is
`providers.ukb_b.provider_metadata`'s -- the exact-ID check (`json.id` must be
the declared id, case-insensitively), the batch check (`ukb-b`), and its
contract (`unit` -> the effect scale, a usable `ncase`/`ncontrol` pair ->
`case_control`, otherwise `sample_size` -> `total`) -- so the table agrees with
the resolution record #219 froze.

| Provider JSON field | Canonical column |
|---|---|
| `id` (`UKB-b-<n>`) | `source_analysis_id`, `source_trait_id` (the registry's `ukb-b-<n>`) |
| `trait` | `source_trait_label` |
| `population` | `source_ancestry_label`, and its tracked-map translation as `source_superpopulation` |
| `ncase`, `ncontrol`, `sample_size` | `study_design`, `sample_size`, `n_cases`, `n_controls` |

Its translations, and only these:

- **Study design.** A usable `ncase`/`ncontrol` pair is a `case-control` row,
  carrying both counts; otherwise the provider's `sample_size` is a
  `quantitative` row's total, and no counts are carried -- a zero where counts
  do not apply is the absence-vs-zero confusion the bundle contract refuses
  (#133). A JSON with neither a pair nor a sample size is refused by name, as
  is one whose `id` or `batch` does not match, whose declared Source Trait
  Label disagrees with the provider's, or whose `population` the tracked map
  cannot translate.
- **No declared effect scale.** Every ukb-b Analysis is on the SD scale (the
  provider's `units` is `SD` for all 2,514, the 1,846 binary traits included),
  and the release config's method tiers say so (`sd` /
  `declared_standardised`); the adapter writes no `declared_effect_scale` that
  could drift from them.
- **Collection-wide facts are not written.** The GRCh37 build, the UK Biobank
  terms of access, `MRC-IEU` and the `ukb-b` analysis group are the same for
  every Analysis, so the release config's `defaults` supply them (#287). The
  First Author is not one of those: the schema has no release-wide default for
  it, and the provider JSON carries `author` per Analysis, so the adapter writes
  each row's `first_author` from it -- and refuses a provider JSON that records
  none, rather than emitting a blank author.
- **Ancestry is a source label, never an assignment.** `source_superpopulation`
  is the provider's `European` translated through the tracked map; nothing here
  claims `af_assigned`.

Example:

```text
source_analysis_id  source_trait_label                     source_trait_id     source_ancestry_label  source_superpopulation  study_design    sample_size  n_cases  n_controls
ukb-b-10001         Operative procedures - secondary …     ukb-b-10001         European               EUR                     case-control    463010       6661     456349
ukb-b-10787         Standing height                        ukb-b-10787         European               EUR                     quantitative    461950
```

### The legacy OpenGWAS adapter

`src/manifest_generation/providers/opengwas/source_metadata_adapter.py` writes the
`opengwas-ieu-ab` table (#647) from the data session's lists, read through a
checksummed copy named by its content
(`resources/generators/opengwas-legacy-eur-hybrid/inputs/<digest>/`,
`pixi run opengwas-legacy refresh`); it never reads the data session's working
directory directly, which another session is still editing. The splice list's
`ieu` and `bbj` rows with status `in` are the rows: no other study is written. Each study's
facts come from the legacy site's own JSON (`ieu-ab-legacy-metadata.tsv`), else the
legacy public catalogue's entry (`ieu-ab-triage.tsv`), and a study in neither is
refused by name.

The code serves each legacy collection, one per release config: `opengwas-ieu-ab` for
OGS-00011, and `opengwas-legacy-eas` for OGS-00032, whose Biobank Japan studies (`bbj-a`)
the splice list marks `bbj`. `opengwas-legacy --config <release config>` says which, and
the collection's id, its `inputs/` and its connectors folder follow from that config.

| Legacy field | Canonical column |
|---|---|
| `id` | `source_analysis_id`; the Store keeps it as the Analysis's id |
| splice list `trait` | `source_trait_label` |
| `ontology` | `source_trait_ontology_id`: a `;` or `,` list, `EFO_0004465` written `EFO:0004465` |
| `population` | `source_ancestry_label`, and its tracked-map translation as `source_superpopulation` |
| `ncase`, `ncontrol`, `sample_size` | `study_design`, `sample_size`, `n_cases`, `n_controls` |
| splice list, then legacy `unit` | `declared_effect_scale`: `log_or` for log odds, `sd` for SD units |
| the same `unit` | `original_effect_scale`: `log_or`, `sd` (`SD (cm)` too), `mmHg`, or the unit as given; `not stated`, and listed, where missing or unreadable |
| `pmid`, `doi`, `author`, `consortium` | `publication_pmid` (else a reviewed one, below), `publication_doi` (percent-decoded), `first_author`, `consortium` |

- **Case-control needs both counts.** Both positive make a `case-control` row; a
  missing N is then their sum. Otherwise the row is `quantitative` with no counts,
  as the data session's effect-scale screen declared it, so the scale screened is
  the scale the method tier stores.
- **Missing stays missing, and is listed.** `NA`, `\N`, a blank and a PubMed ID of
  `0` are "the source gives none". A PubMed ID the data session found for an
  `ieu-b` study (`ieu-b-papers.tsv`) fills a gap only at confidence `sure` or
  `likely`; so does one in the data session's reviewed `pmids.tsv` (columns
  `analysis_id`, `pmid`, `confidence`, `basis`), a snapshot input, for a study
  still without one. A row there for a study off the list, listed twice, with a
  PubMed ID that is no positive integer, or disagreeing with the papers table
  refuses the table. `<stem>.provenance.yaml` lists, per field, every study
  missing it, the studies read from the catalogue and the IDs taken from each
  table.
- **The unit of the original effects is the source's.** `original_effect_scale`
  is an optional Source Metadata Table column: a collection that carries it
  reports each Analysis's own unit (ieu-b-38's mm Hg), apart from the scale the
  Store keeps. A blank cell is never filled with the method tier's default:
  Manifest Generation refuses to resolve that Analysis until an
  `effect_scale_decisions` row decides it. The legacy adapter writes no blank: a
  study whose source gives no unit, or one that states no scale (`arbitrary
  score`, `beta_bolt`, a bare `ratio`), gets the words `not stated`, which is what
  is known; its stored scale is still the screen's or a reviewed row's. The column
  has no closed vocabulary and nothing downstream reads it as a scale. Any other
  unit is kept as written.
- **Year, sex and the unit as written have no column.** They go beside the table
  in `<stem>.facts.tsv`.
- **The trait ontology** is the legacy term when there is one (about a quarter of
  the studies); otherwise the pipeline's Trait Ontology Mapping looks the label up
  in the canonical table, and a label it does not hold is `unmapped`.

## Acquisition Manifest

What acquisition produced for a Source Collection: one row per Analysis it
acquired a file for, or tried to and could not. It records availability, never
intent. A row with a non-ready `status` records *why* acquisition has no usable
file for that Analysis -- an explained absence (see Freeze).

| Column | Required | Description |
|---|---:|---|
| `source_analysis_id` | Yes, every row | The Analysis the file was acquired for: its claim. Unique. |
| `status` | Yes, every row | The readiness vocabulary of `source_inventory.py`: `ok` and `already_present` are ready; `missing_remote_harmonised_yaml`, `header_rejected`, `metadata_rejected`, `data_absent_upstream`, `data_failed`, `yaml_failed`, `dry_run` and `error` record why there is no usable file. A Source Collection whose acquisition only *records* identities re-verifies them instead, and reports `missing_file`, `missing_index`, `size_mismatch`, `checksum_mismatch`, `index_mismatch`, `bad_index` or `integrity_failed` (`SOURCE_VERIFICATION_STATUSES`, #289). An unknown status is refused. |
| `location` | Column yes; value on every ready row | The exact local path acquisition wrote. Becomes the inventory's `data_file`. |
| `bytes` | Column yes; value on every ready row | The file's size in bytes, with no leading zero. Becomes `data_bytes`. On a refused row it is the size the run holds the Analysis to (see the FinnGen writer below). |
| `sha256` | Column yes; value on every ready row | The file's lower-case sha256. On a refused row it is the digest the run holds the Analysis to, so the refusal does not erase its own pin. |
| `source_url` | No | Where the file was fetched from. Becomes `data_url`. |
| `sidecar_location`, `sidecar_url`, `sidecar_bytes` | No | A per-Analysis metadata file acquisition fetched with it (GWAS-SSF `-meta.yaml`). Become `yaml_file`, `yaml_url`, `yaml_bytes`. |
| `error` | No | The acquisition error, when there was one. |
| `original_location`, `original_sha256`, `reformat_tool` | No; all three or none | Lineage of a file acquisition changed: the original's path and sha256 and the tool, with its version, that changed it. Only on a ready row. Acquisition changes a file in two cases: a structural change no reader or Column Map can cope with, such as splitting one file into one per Analysis, and filtering it to a release's region policy (#300, below). |
| `original_bytes` | No; only with lineage | The original's size. It stands in for `original_sha256` only for an original filtered before acquisition checksummed it, and since deleted: Chen 2023's files, filtered by the retired R generator, whose `filter_summary.tsv` recorded each original's size and no checksum. |
| `fault`, `repair` | No; both or neither, only with lineage | The reviewed source defect and the correction acquisition made in this copy (ADR 0046 §9). `original_sha256` is the input's checksum and `sha256` the corrected copy's; both are required. The original is kept. |
| `repair_parameters` | Only with `repair`; required in effect for the counted repairs (`linear_0_1`, `neff_z_to_log_or`, `per_genotype_sd_standardised`, `per_genotype_sd_lmor`) | What the copy was made with, from its `repair-source` record, one canonical JSON object bound to the copy by `sha256` (#643): `case_fraction`, and for `neff_z_to_log_or` also `neff_expected`. A `per_genotype_sd_*` copy's factor besides `1/sqrt(2p(1-p))` is `1/sqrt(k(1-k))` or `sqrt(k(1-k))`; a `linear_0_1` copy's factor is `1/(k(1-k))`, so Manifest Generation refuses to resolve a copy whose parameters are not those the reviewed counts give, and refuses one that records none. |
| `region_policy` | No; only with lineage | The region policy a region-filtered file was filtered to: one JSON object with sorted keys and no spaces, naming `region_policy_id` and `association_coverage` (`signals_only` or `cis_and_signals`), `trans_flank_bp` and `suggestive_lead_min_distance_bp` (whole bases), `significant_p` and `suggestive_p` (in (0, 1]), the QC panel's `resource_id` and `sha256` (every policy keeps one, ADR 0036), for a policy that keeps suggestive ranges `suggestive_flank_bp` (whole bases) and `suggestive_min_maf` (in (0, 0.5]), both or neither, and for a cis policy `cis_flank_bp` and the `target` span used (`chromosome`, `start`, `end`), which only an Analysis with none under a policy with `untargeted_keep_signals` leaves out. A policy missing any of them, or a cis flank or target on a signals-only one, is refused. |
| `source_probe_id`, `members` | No; both or neither, only on a ready row | A BESD file set several Analyses share (#291): `location` is the file set's prefix, `source_probe_id` the `.epi` probe this Analysis reads, and `members` one JSON object with sorted keys and no spaces naming exactly `.besd`, `.epi` and `.esi`, each with its `bytes` and lower-case `sha256`. The `bytes` and `sha256` columns are the `.besd` member's and are refused if they are not. Identity and verification are defined once, in the [release metadata schema](../release-metadata-schema.md#besd-file-sets). |

A duplicate `source_analysis_id` is refused, and so is a file -- a `location`
or `sidecar_location` -- claimed by two rows.

**A file set is the one shared claim.** Rows with `members` may share one
`location`, because a BESD file holds an Analysis per probe. They are accepted
only when every claimant records identical `members` and each `source_probe_id`
is claimed once in the file set; a member whose size or sha256 differs between
claimants, or a probe claimed twice, is refused by name. A plain file is still
one Analysis's, and a file set's prefix may not also be a plain row's `location`.

### Repaired acquisition

A source whose reviewed effect-scale fault cannot be repaired in the Store is corrected in a copy before resolution (ADR 0046 §9):

```sh
pixi run repair-source reviewed-repairs.tsv --out-dir <repaired files> --jobs 4
```

The table has exactly `analysis_id`, `source_file`, `repair`, `n_cases`, `n_controls`, `source` and `reason`, with no Analysis twice. `repair` is one of `source_repair.REPAIRS`; the commonest are below. Each row writes `<analysis_id>.h.tsv.gz` and `<analysis_id>.repair.json`. The JSON names the fault, repair, review source and reason, both checksums, the tool version and its row counts. The Acquisition Manifest row for the copy carries the same fault and repair beside its ordinary lineage. The source is never changed or deleted, and an output directory that would overwrite it is refused.

`se_from_p` blanks the reported SE and both interval bounds where beta and a P-value in `(0, 1)` can supply a new SE. It keeps all three where P is zero (including a value that underflows to zero), beta is zero or has no usable effect, or P is missing or invalid; the record counts each case, and no association row is dropped. `per_genotype_sd` divides beta, SE and interval by `sqrt(2p(1-p))` using the row's frequency, and blanks those values where no frequency is usable. `linear_0_1` multiplies them by `1/(k(1-k))`, where `k` comes from positive reviewed case and control counts. The scale-changing repairs refuse a row whose effect is held as an odds ratio.

Three repairs turn effects round for the allele the row states. They change a sign, or invert an odds ratio, and turn its interval round with it; the SE, P-value and frequency stay. `reverse_effects` does so on every row. `reverse_common_allele` is for effects given for the minor allele: it reverses rows whose stated allele has a frequency above 0.52, and blanks the effect from 0.48 to 0.52, where the sample's minor allele isn't known, and where no frequency is usable. `reverse_swapped_z` is for a file whose only effect is a z-score that kept its sign where the GWAS Catalog swapped the alleles: it reverses rows with `hm_code` 6, 8, 11 or 13. Such files need a review each: the signs of variants in strong LD must agree with the sign of their correlation after the repair and not before.

That check compares variants within a study, so it passes a study reversed throughout, and one whose statistic carries no direction (GCST90809456 to 462, where every minor allele's z-score is positive). A review therefore also looks at the share of minor alleles with a positive effect, which is about half in a sound study, and at the correlation with other studies of the same trait.

`beta_in_odds_ratio` is for a file whose `odds_ratio` column holds betas. It renames the column to `beta`. The GWAS Catalog's harmonisation inverts an odds ratio where it swaps the alleles, so on rows with `hm_code` 6, 8, 11 or 13 the column holds 1/beta, and the repair writes -1/value there, for the effect and its interval. It refuses a file with no negative value in the column, or where beta over its SE isn't the P-value's z-score on more than 1% of rows.

`blank_chromosome_x` is for a file whose effects are wrong on chromosome X alone. It blanks the effect, SE and interval there and leaves every other cell, so the engine reads no association on X. It refuses a file with no row on X. GCST005626 needs it: its `odds_ratio` column holds betas on X and odds ratios elsewhere.

Two repairs change a scale by formula (ADR 0046 §9). `z_to_beta` is for a file whose effect is a Z-score: it writes `beta = z/sqrt(2p(1-p)(n + z²))` and `SE = 1/sqrt(2p(1-p)(n + z²))` from the row's `effect_allele_frequency` and its `n` (or `N`), the engine's own z-score formula, so `beta/SE` is the z and P stays. It reads z from `beta` beside an SE of exactly 1 on every row, or, where there is no `beta`, from a `z-score`, `z_score`, `Zscore`, `ZScore` or `z` column beside an SE missing on every row, which it renames `beta`; a duplicate z-score beside `beta` is not read. It refuses any other file, and one whose `|z|` differs from the z of its P by more than 1e-5 in more than 1 row in 10,000; the record gives the form read (`z_form`), the rows compared and disagreeing, and the largest difference. A row with no z, no frequency in (0, 1) or no positive `n` is blanked and counted: a z-less row's SE of 1 is no precision. "Missing" is the engine's missing cells and the Catalog's `#NA`, which the engine's reader takes as it takes any cell that is not a number, as no value (it derives an SE from P for it, as for `NA`); every repair reads `#NA` as no value, without parsing it cell by cell. An infinite SE is a value, and refused. An `effect_scale_decisions` row names it with scale `sd` and no counts, and the Analysis is built `declared_standardised` with `original_effect_scale` `z_score`. `or_to_log_or` is for a harmonised file whose `beta` holds an odds ratio, negated where the alleles were swapped: it writes `beta = sign(beta) ln|beta|` and keeps the SE, which is already on the log scale. A zero `beta` is no odds ratio and is blanked with its SE and counted. It refuses a file with an `odds_ratio` of its own, and one whose median `ln|beta|` is more than 0.05 from 0 (`median_abs_beta` in the record), and one where more than 1% of the converted `|beta|` are under 0.1 (`abs_beta_under_0_1`): an odds ratio is never near 0, and an ordinary beta nearly always is. The share is from real files: GCST002047 has none, 59 of 61 sampled GWAS Catalog `odds_ratio` columns 0.04% or fewer (the other two hold log odds ratios and fail the centring), and 279 of 285 sampled `beta` columns more than 1%, the other 6 failing the centring. Its decision has scale `log_or`.

`inverse_se` is for a file whose `standard_error` column holds 1/SE (GCST90726610: `|beta| x standard_error` is the z of P on every row). It writes the reciprocal, blanks an interval beside it that is not beta ± 1.96 corrected SEs (to 5%), and keeps and counts a cell that is no positive number. Unlike `se_from_p` it gives a beta of 0 its SE, where `se_from_p` would keep the wrong one. It judges the file on the rows whose P can tell the two apart: those where `|beta|` over the written SE and over its reciprocal differ by more than 0.1 (a P of 0 counts as a |z| of at least 37). It refuses a file with such rows for fewer than half of those it rewrites, one whose repaired `|beta/SE|` is over 0.05 from the P-value's |z| on more than 1% of them (`beta_z_rows` and `beta_z_share_apart` in the record), and one with a reciprocal the Store would leave out (over 65,504). A version 7 copy, made before these checks, stands in a repeat run only if it passes them and has the same text.

Several files are repaired at once by a process each, with `--jobs` divided among them: reading files in threads of one process serialised them on its GIL (#643). Those readers stage their copies in directories the command made, and only the command publishes them; one file at a time runs in the command's own thread. An interrupt waits while a staging directory is made or a copy published, and otherwise stops the run where it is: SIGTERM or SIGINT to it, or a reader's death, which fails the run at once and names the file, stops every reader and band worker and removes every staging directory. A worker or reader exits when the process that started it does, even one killed outright. A repeat run takes a version 5 receipt as this version's for the eleven repairs version 6 left as they were (`beta_in_odds_ratio` among them), and a reversal's of any version, with every other check kept and the recorded version left as it is. The 24 Z-score files of OGS-00032 and GCST002047, 327 million rows, take 48 s at `--jobs 112` on 128 cores, with at most 26 GB resident across the processes.

### Region-filtered acquisition

A release whose config declares a `region_policy` ([release config](release-config.md#region_policy))
is acquired filtered, for scale (ADR 0036, clarified by #300):

```sh
python3 -m manifest_generation.region_filtered_acquisition \
  --config <release config> --originals <originals' Acquisition Manifest> \
  --out-dir <filtered files> --out <Acquisition Manifest> [--workers N] [--keep-originals]
```

It reads the Acquisition Manifest of the downloaded originals, checks each
original's sha256 against it, filters the original with the shared region
filter (`manifest_generation.region_filter`) into `<out-dir>/<id>.filtered.tsv.gz`,
records the filtered file's location, size and sha256 with its lineage
(`original_location`, `original_sha256`, `reformat_tool`, `region_policy`), and
syncs the manifest. Only then does it delete the original: a failure to record
leaves the original in place. An Analysis the originals' manifest records as
unavailable stays an explained absence. A re-run resumes only a run that is
this one: before anything is skipped, filtered or deleted, the plan and the
summary beside the manifest (below) must both be present with the sha256s its
run record binds, and every Analysis the output manifest records must still
be a ready original of this run, filtered
from that original (location and sha256), to this run's region policy, QC
panel and target, into a filtered file that still has its recorded size and
sha256. Any difference refuses the run, naming each Analysis, and deletes
nothing; otherwise an original an interrupted run left behind is deleted.
`--keep-originals` only reads the originals and never deletes one: for
originals a built release still cites, such as Sun 2018's (OGS-00007), so the
lineage names them where they are kept. A cis policy refuses the run if an Analysis has no
target span in the Source Metadata Table, unless the policy sets
`untargeted_keep_signals`; such an Analysis then keeps its signals and QC rows only.

The filter is the retired R `gwas-ssf-ragged` generator's, reproduced row for
row: every row within `cis_flank_bp` of the target (cis only); every row within
`trans_flank_bp` of a row outside the cis window with `p_value <= significant_p`,
the flanks merged; of the other rows with `significant_p < p_value <= suggestive_p`,
the strongest first, each kept only when every lead already kept on its
chromosome is more than `suggestive_lead_min_distance_bp` away (equal p-values in
file order); and every row at a QC-panel position, whatever its p-value, so
Analysis Resolution can still measure ancestry and phenotype SD. A row with no
position or p-value is dropped. A policy that declares `suggestive_flank_bp` and
`suggestive_min_maf` also keeps every row within that flank of a suggestive row
outside the cis and significant regions whose minor allele frequency is at least
the floor; a lead inside such a range is part of it, not a region of its own. The
source must have an `effect_allele_frequency` column. Kept rows are the source's own lines, with its
header: the filter selects and never reformats.

Before a filtered file's row is recorded, its plan and counts go beside the
manifest, as the R filter recorded them, and the run record is rewritten to
bind them:

- `<manifest-stem>.sparse-regions.tsv`, one row per region kept, in R's
  columns (`analysis_id`, `region_id` = `<id>__<cis|sig_trans|suggestive|qc_panel>__<nnn>`,
  `region_kind`, `chromosome`, `start`, `end`, `source_genome_build`,
  `target_id`, `target_label`, `lead_variant_id`, `pvalue_threshold`,
  `n_variants_retained`, `region_policy_id`): the cis window and each merged
  significant-trans and suggestive range with the rows kept in it, each suggestive lead as a
  one-base region named by its `variant_id` (else `rsid`), and the QC-panel rows
  kept on each chromosome, first to last;
- `<manifest-stem>.filter-summary.tsv`, one row per filtered file:
  `analysis_id`, `status`, `error`, `source_url`, `downloaded_bytes`,
  `input_rows`, `retained_rows`, `retained_fraction`, `cis_rows`,
  `significant_trans_regions`, `significant_trans_rows`, `suggestive_leads`,
  `qc_panel_rows`, `output_file`, `output_bytes`, `checksum_algorithm`,
  `checksum` -- R's columns without its per-run attempt and timing ones.

`<manifest-stem>.meta.yaml` records the run: the originals' manifest and its
sha256, the filter tool, the policy, and under `evidence` each of the two files'
`path` and `sha256`. Freeze checksums it into the inventory's provenance, and a
candidate carries both files' selected rows into its bundle
([schema](../release-metadata-schema.md)).

**A release reads only files filtered to its own policy** (#282 review).
Preflight refuses, before resolution, a frozen acquisition that is not the
release config's, and rendering refuses it again however the stages are run
(`region_filtered_acquisition.region_lineage_problems`). Every ready row of the
frozen Acquisition Manifest must record, as its `region_policy`, the config's
policy, its QC panel's `resource_id` with the sha256 the panel has now, and
for a cis policy the target span the frozen Source Metadata Table gives the
Analysis. The pass lineage the freeze bound must name both the plan and the
summary, each still with the sha256 its run record binds, and the summary must
cover every ready Analysis. A changed flank, threshold, QC panel or target
therefore refuses the files filtered under the old one, naming each Analysis
and what differs: their rows are the old policy's, so they are re-acquired
and re-frozen. A policy declared over files nobody filtered is refused the
same way, and a config with no `region_policy` refuses region-filtered files
and their evidence.

### Files the retired R generator filtered

OGS-00006 (Chen 2023) was built from files the R `gwas-ssf-ragged` generator
filtered, deleting each original.
`src/manifest_generation/providers/gwas_catalog/legacy_ragged_acquisition.py`
writes the Acquisition Manifest of its filtered files as they are, with
lineage from its `sidecars/filter_summary.tsv`: `original_location` (the URL R
downloaded), `original_bytes` and no `original_sha256` (R recorded none), R's
policy, and the tool. A file whose sha256 is the one R recorded is the R
generator's output. One whose sha256 differs is accepted only when the
reviewed list of re-materialisations
(`resources/generators/gwas-catalog-ragged/ogs-00006-rematerialised-2026-09-15.tsv`)
names its (recorded, on-disk) sha256 pair -- the 198 files
`materialise-gwas-ssf-ragged.R` re-created from `sparse_regions.tsv` on 15 Sep
2026, each holding R's rows plus the multi-allelic siblings of some of its
leads -- and its tool then says so. Any other difference is refused, naming
the Analysis, and nothing is written. Its run record checksums the list and,
as `evidence`, the bundle's own `sparse_regions.tsv` and `filter_summary.tsv`,
which a regenerated candidate carries unchanged.

### Pass lineage

An acquisition writer may record the passes a manifest was written from in
`<manifest-stem>.meta.yaml` beside it (`acquisition_manifest.pass_lineage_path`).
Freeze checksums that file into the inventory's provenance when it exists.

The GWAS Catalog's writer,
`src/manifest_generation/providers/gwas_catalog/write_acquisition_manifest.py`,
overlays the EBI downloader's per-pass status manifests -- earliest first; a
later pass wins for every `analysis_id` it covers and may not regress a ready
Analysis -- and records each pass's path, sha256, size, row count, readiness
counts and overrides there. The pass columns, their parsing, the overlay and the regression check are this writer's alone (#347): no shared module knows the download manifests' shape. It drops the download manifests' study columns
(intent, the table's job) and per-run `seconds`.

An overlay can add or replace a row but never remove one, and freeze refuses an
Acquisition Manifest entry no Analysis claims. So when a refresh's candidate
table (`ebi-studies.r`'s output) no longer lists a candidate, the writer's
`--retire` names it in a reviewed table (#491). That table has exactly the
columns `analysis_id` and `reason`, a non-empty value in both on every row, and
no `analysis_id` twice. The writer leaves each retired Analysis out of the
manifest, and records it in the pass lineage under `retired`: the table's
`path` and `sha256`, and per Analysis its `reason`, its merged `status` and the
`last_pass` that covered it. A retired Analysis that no pass covers is refused,
and so is a table that breaks the column rules; nothing is written. The EUR
Hybrid's table is
`resources/generators/gwas-catalog-eur-hybrid/acquisition-retirements.tsv`.

Example (abridged):

```text
source_analysis_id  status                          location                                          bytes     sha256     source_url                                    sidecar_location                          sidecar_bytes
GCST000028          ok                              /data/…/17463246-GCST000028-EFO_0001360.h.tsv.gz  35279386  fd598567…  https://ftp.ebi.ac.uk/…/…EFO_0001360.h.tsv.gz  /data/…/…EFO_0001360.h.tsv.gz-meta.yaml  811
GCST000803          missing_remote_harmonised_yaml
```

### The FinnGen acquisition writer

`src/manifest_generation/providers/finngen/acquire.py` has two interfaces. The
canonical one is the writer a release config's connectors name:

```sh
python3 -m manifest_generation.providers.finngen.acquire \
  --manifest <provider endpoint manifest> --source-dir <dir> --out <acquisition manifest>
```

It fetches every listed endpoint's file into `--source-dir` (resumable: `.part`
files and HTTP Range; a complete file is checksummed and kept, never refetched)
and writes the manifest above, plus `<manifest-stem>.meta.yaml` pass lineage. An
endpoint upstream no longer serves is `data_absent_upstream`; a failed transfer
is `data_failed`; the manifest is written either way and the run exits non-zero,
so an unattended retry reuses every completed file.

The second is a **compatibility mode** the R era used, because its generator
emitted a working bundle before acquisition ran; it stays because the recorded
receipts of OGS-00003 and OGS-00017 cite it (#288):

```sh
python3 -m manifest_generation.providers.finngen.acquire --release-dir=<dir>
```

It reads `<dir>/analyses.tsv`, fetches each row's `source_url` into its
`source_file` with the same downloader, writes the rows back with `checksum` and
`size_bytes` filled, writes `<dir>/sidecars/downloads.tsv` with the download
evidence, merges `checks.files` into `<dir>/validation.yaml`, and records the
same acquisition as the shared Acquisition Manifest at
`<dir>/acquisition-manifest.tsv`. The two interfaces are exclusive: combining
`--release-dir` with `--manifest`, `--source-dir` or `--out` is refused.

**A recorded digest is identity evidence.** In the canonical mode, the manifest
at `--out` is the pin, read from every row that carries a digest whether that row
is ready or refused. An existing file whose bytes no longer match is refused by
name -- status `data_failed`, `location` empty, the error naming the Analysis and
both digests -- and never re-hashed into a fresh row. A fresh download is held to
the same pin and refused *before* promotion if it does not match. A refused row
keeps the pin in `bytes` and `sha256`, so the next retry is held to it rather
than accepting the bytes the previous run refused; only a ready row's `bytes` and
`sha256` describe a file on disk. In compatibility mode a row's own `checksum` is
the pin, as the R emitter leaves it blank on a fresh emit: a mismatch refuses the
bytes before promotion, leaving the staged `.part` file and the recorded checksum
untouched.

### The dbGaP MVP acquisition writer

The dbGaP MVP acquisition
(`src/manifest_generation/providers/dbgap/mvp/acquire_dbgap_phs002453.py`,
`manifest`) writes one manifest for the whole Source Collection, not one per
candidate store key (#290). A mapped Analysis whose converted file is absent
is an explained absence with status `data_absent_upstream` and the path it
would have had. `--recorded-manifests` lets it reuse the sha256 the
acquisition recorded while converting, re-checking each file's size, so a
metadata-only reproduction does not re-read the corpus; without it the writer
hashes the files itself.

Every ready row carries the reformatting lineage ADR 0036 requires (#290
review). The original is a member of a published tar, so `original_location` is
`<tar path>#<member>`; `original_sha256` and `original_bytes` are the extracted
member's own, cross-checked against the deposit's table of contents (the tar
itself is deleted after extraction, so only its recorded md5 survives, and it
identifies the container rather than these bytes); and `reformat_tool` names
the code that actually rewrote the file, never the code writing the manifest
(#290 review). `convert` records its own `module_sha256` and the executing
commit in a receipt under `GIA/convert-receipts/`, which a later `manifest` run
reads; for files acquired before that, `--conversion-history` reads a
conversion run's own record (`parent-run-summary.json`'s `code_sha` and
`refresh-receipt.tsv`'s per-Analysis action), so a file it converted carries
that commit and a file it only re-canonicalised carries
`sha256:unrecorded` with the evidence searched, because no conversion-time
record names that code. A rewritten file whose extracted original is gone is
refused by name rather than given an invented identity.

### The ukb-b acquisition writer

ukb-b's files were copied into the mirror, not downloaded by an acquisition
run, so there is no transfer to report. What the restored inventory recorded
once is the mirror's identity, and
`src/manifest_generation/providers/ukb_b/write_acquisition_manifest.py` turns
that record -- never a fresh read of 425 GB -- into the canonical manifest
(#289):

```sh
python3 -m manifest_generation.providers.ukb_b.write_acquisition_manifest \
  --declared-selection resources/inventories/ukb-b-restored-2026-10-11.declared-selection.tsv \
  --source-dir /data/opengwasdb/raw/gwas-vcf/ukb-b \
  --checksums <the recorded checksum receipt> \
  --integrity <the recorded integrity receipt> \
  --verification <the recorded deep-verification report> \
  --out <acquisition manifest>
```

One row per declared Analysis, with its VCF (`location`, `bytes`, `sha256`) and
its provider JSON as the sidecar (`sidecar_location`, `sidecar_bytes`). The
readiness `status` is derived from the recorded evidence *and* the cheap checks
a writer can make without reading a byte, in this order, so the most
fundamental failure is the one reported: the file is still there
(`missing_file`), its size is still the recorded one (`size_mismatch`), the
deep verification still holds the recorded sha256 (`checksum_mismatch`), its
`.tbi` is still there (`missing_index`), the index is still the recorded one
(`index_mismatch`), and the compressed stream and index still open
(`integrity_failed`, `bad_index`). A non-ready row keeps the recorded location,
size and sha256 -- the identity the run holds the Analysis to -- and its
`error` says which check failed and what it saw.

The deep verification report is **required**, and it is evidence or it is
refused. It must be a JSON object carrying `ok` and `deep` (both booleans),
`rows` (the number of files it verified) and the four per-Analysis lists
`missing`, `size_mismatch`, `checksum_mismatch` and `index_mismatch`; a report
that verified nothing is not evidence, so `{}`, a shallow report (`deep:
false` -- it compares sizes and mtimes, never a checksum), `rows: 0`, a report
whose `rows` is not this Selection's size, one that names an Analysis the
Selection does not contain, one whose `ok` is `true` while it lists failures,
and one whose `ok` is `false` while it names none are each refused by name.
Every failure it lists becomes that row's non-ready status, `missing`
included, so a file the verification found absent is a `missing_file` row with
the reason rather than a ready one.

The writer refuses a declared Analysis the recorded evidence does not cover,
a recorded file outside `--source-dir` or not named `<id>.vcf.gz`, and a
missing provider JSON sidecar: silently marking one ready, or inventing an
identity for it, would be guessing about a frozen input. It records each
receipt's path, sha256 and row count beside the manifest
(`<out-stem>.meta.yaml`), plus how many Analyses the verification refused,
which freeze checksums into the inventory's provenance as the pass lineage.

### The legacy OpenGWAS acquisition writer

`src/manifest_generation/providers/opengwas/write_acquisition_manifest.py` writes
the `opengwas-ieu-ab` manifest (#647). Each study's file is the splice list's
`source_file`; it is hashed once, and its chain is followed back to the legacy
GWAS-VCF through the record each step left beside the file it wrote, every link
checked by checksum:

| Step | Record | Folder |
|---|---|---|
| lift GRCh37 → GRCh38 | `<id>.conversion.json` | `gwas-ssf/ieu-ab/`, or `gwas-ssf/bbj-a/` for Biobank Japan |
| merge an X-chromosome pair | `<id>.merge.json` (both halves' lifts followed) | `gwas-ssf/ieu-ab-merged/` |
| drop frequencies | none: the copy is compared with its lifted file, every column but the frequency, which must be `NA` | `gwas-ssf/frequency-dropped/` |
| fill frequencies from an LD panel | `<id>.frequency.json` | `gwas-ssf/panel-frequency/ieu-ab/`, or `gwas-ssf/panel-frequency/bbj-a/` |
| repair | `<id>.repair.json` | `gwas-ssf/repaired/` |

The records are read first, and each names the files it read and wrote and
their sha256s. Every distinct file the chains name -- lifted copies, merged
halves and the original VCFs included -- is then hashed once, across all studies,
in parallel, and compared with what its records claim: a file that changed since
a record was written is a `checksum_mismatch` row naming it, a file that is gone a
`missing_file` row, and a file no record explains an `error` row. Two records
claiming different checksums for one file are a `checksum_mismatch` too. Hashes
are kept in a cache keyed by path, size and modification time
(`/data/opengwasdb/raw/opengwas-ieu-ab/connectors/sha256-cache.tsv`), with each
frequency drop already compared, so a refresh reads only what changed. The
frequency-drop comparison streams both files through `pigz` and `cut`, never a
Python row loop: 100 million rows in about 8 s. The manifest carries one level of lineage
(the Repaired acquisition and lift cells above): a repaired file names the file it
repaired, its fault, repair and parameters; a file lifted once and maybe filled
names its VCF and carries the `lift` cell; a merged file names its first VCF. The
whole derivation, every step's input and output checksums and its record's
checksum, is the pass lineage (`<stem>.meta.yaml`), which freeze checksums into
the inventory. A panel fill recorded before `--fill-gaps` (#649) filled every row.
`pixi run opengwas-legacy refresh` runs both writers and freezes the inventory
in a staged set, and points the release config at it only once all are written.

### eQTLGen (BESD)

eQTLGen's cis-eQTL summary statistics (the 2019 whole-blood meta-analysis, 31,684
samples) are one genome-wide BESD file set,
`/data/opengwasdb/raw/eqtlgen/eqtlgen-sparse`: an Analysis per probe, an Ensembl
gene. Its connectors are two modules in
`src/manifest_generation/providers/eqtlgen/`, and nothing source-specific is in
the pipeline.

**The metadata adapter** (`source_metadata_adapter`) writes the Source Metadata
Table from a BESD file set, one row per probe:

```sh
python3 -m manifest_generation.providers.eqtlgen.source_metadata_adapter \
  --prefix <file set> --tissue whole_blood --sample-size-table <per-pair table> \
  --first-author Võsa --publication-pmid 34475573 --gene-symbols <gene-symbols.tsv> \
  --out <source metadata table>
```

`source_analysis_id` is the bare probe id, the id `build-ragged-besd` gives the
Analysis when the Build Recipe passes it no `tissue`, so no Store-identity column
is declared. It is never `<probe>::<tissue>`, as OGS-00001 and OGS-00002 named
theirs: an `analysis_id` never contains `:` (issue #319), and `bundle.check()`
refuses one that does. `source_probe_id` is the probe,
`source_trait_label` the gene's published symbol (below), `study_design` is `quantitative`, `tissue` is the operator's statement
(never a default) and `sample_size` is the probe's maximum published N, as below.
The tissue is recorded in its own column, never in the id, and a blank or padded
`--tissue` is refused before anything is written.
The probe is the target: `target_ensembl_gene_id` is the probe,
`target_chromosome` its chromosome, and `target_start` and `target_end` both its
base pair, a one-base span (the file gives a position, not the gene's extent). It
declares no ancestry label (Assigned Ancestry is measured), no build (the release
config's `defaults.source_genome_build`, `GRCh37`) and no trait ontology term. A
chromosome outside the vocabulary, a repeated probe or a short row fails the whole
adapter, by line and probe.

**Publication and labels.** `first_author` and `publication_pmid` (Võsa et al.,
*Nature Genetics* 2021, PMID 34475573, DOI 10.1038/s41588-021-00913-z) are adapter
arguments written on every row and recorded, with the label counts, in
`<table>.provenance.yaml`. The Analysis Label (`source_trait_label`) is eQTLGen's
published `GeneSymbol`, which the `.epi` does not carry. `gene_symbols`
(`python3 -m manifest_generation.providers.eqtlgen.gene_symbols --url <published
cis-eQTL file> --epi <file set>.epi --out gene-symbols.tsv`) streams the published
file once and writes the small `gene`/`gene_symbol` connector input, with its URL,
the compressed file's sha256 and byte count and the download date in
`gene-symbols.tsv.meta.yaml`. A gene given two symbols is refused by name; a probe
with none keeps its Ensembl id as the label and is counted. The map feeds the
label only: `analysis_id` and `source_probe_id` stay the bare Ensembl ids. The
`source_url` (`https://eqtlgen.org/cis-eqtls.html`) is an `acquire --source-url`
argument, written on every Acquisition Manifest row and recorded in the pass
lineage; a resume with another URL is refused like any other changed lineage.
The full release's map has 19,250 of 19,250 probes with a symbol, from the
2019-12-11 file (3,880,187,026 bytes).

**Sample size** is the probe's maximum pair N **as published** (#282): the largest
`NrSamples` the per-pair table (the sample-size table below, the same file
`build-ragged-besd --sample-size-table` stores as the `n` plane) holds for the probe.
The adapter reads only the `.epi` and that table, never the BESD's beta and SE, so an
Analysis's `sample_size` equals the maximum of its own stored `n` and is an observed
count, not a recovered one (spec section 8). It no longer takes a study total or caps
anything: the published maximum is at most the study's 31,684. A probe the table has
no pair for, and an `n` that is not a whole number from 1, are refused by name; table
rows of probes the file set does not hold are ignored. The table's path, sha256 and
row count are recorded in `<table>.provenance.yaml`.

An earlier version recovered N from the BESD, `N = 1 / (2p(1-p) se^2) - z^2`, over pairs
with `|z| >= 1`, capped at the study total. Against the published maxima of the full
release that was equal for 5,554 of 19,250 probes, above by at most 13 for 13,645 and
below by up to 1,402 for 51, so it is retired.

- The Analysis's SD is **declared**, not estimated (the release config below), and
  the sample size kind is `variant_level`.

**The sample-size table** (`sample_size_table`) turns eQTLGen's published cis-eQTL
file into `build-ragged-besd --sample-size-table`'s input (opengwasdb#302, ADR
0067), aligned to a BESD file set:

```sh
python3 -m manifest_generation.providers.eqtlgen.sample_size_table \
  --published <cis-eQTL file .txt.gz> --source-url <its URL> \
  --prefix <file set> --out <file set>.sample-size.tsv.gz
```

It writes `probe_id`, `snp_id`, `n` for every (probe, SNP) pair the BESD holds that
the published file also holds, with `n` the published `NrSamples`, probes in `.epi`
order and pairs in BESD order within a probe; a BESD pair the published file lacks
gets no row (the build stores it missing, never estimated). The published file's
(Gene, SNP) pairs are matched by the `.epi` probe id and the `.esi` SNP id. A pair
published twice among those the file set holds, an `.esi` SNP id one probe reaches
twice, and an `NrSamples` that is not a whole number from 1 are refused by name and
nothing is written; the tool never overwrites. Beside the table,
`<table>.provenance.yaml` records the source URL, sha256 and byte count, the BESD
members' sha256s, the table's sha256, and the counts: BESD pairs, published rows,
matched, unmatched (BESD pairs with no published row) and published-only. For
`full-19250` that is 127,339,354 BESD pairs, 127,341,798 published rows, all
matched, 2,444 published-only. It is not bounded streaming: it holds every published pair
the file set could hold in memory to sort and join them, 7.75 GB peak RSS and about 11
minutes on one core for `full-19250` (budget 10 GB). A damaged `.besd` offset table or
length is refused before the published file is read. The `--eaf-reference` is the declared Reference
Resource `ukb-ancestry-mixture-hg38-uk-eaf`: the "United Kingdom" column of
`ukb-ancestry-mixture-hg38`, never an hgdp1kgp-hg38 panel (#348).

**The acquisition writer** (`acquire`) subsets the genome-wide file set to a
release's Selection, because `build-ragged-besd` demands that its file set hold
exactly the probes it builds, and writes the Acquisition Manifest:

```sh
python3 -m manifest_generation.providers.eqtlgen.acquire \
  --config <release config> --source-prefix <genome-wide file set> \
  --out-dir <subset dir> --name <subset name> --out <acquisition manifest>
```

The Selection is the release config's, resolved over the Source Metadata Table it
names, so acquisition and freeze cannot disagree. The subset is written with
`subset_besd.write_besd_subset` -- a standalone `.besd`/`.epi`/`.esi` set, in
Selection order -- under `--out-dir`; the source directory is only read. Every
selected Analysis gets a row claiming the one file set (see
[Acquisition Manifest](#acquisition-manifest)): `location` the subset's prefix,
`source_probe_id` its probe, `members` each member's size and sha256, and
`bytes`/`sha256` the `.besd` member's. Its lineage is the original's prefix, the
original `.besd`'s sha256, and the tool: the subset writer's module and the sha256
of its source. Beside the manifest, `<manifest-stem>.meta.yaml` (the pass
lineage) records the Selection, the probes in order, every original member's size
and sha256, the subset's members and the tool, and the probe, SNP and association
counts of the original and of the subset. The writer keeps only the SNPs a kept
probe references, so a subset of every probe has the original's probes and
associations and can have fewer SNPs (the full eQTLGen set drops 20 unreferenced
SNPs); the counts record that.

A re-run resumes only the run it is: with the manifest present, the subset's
members must still be the bytes it records, and are kept, and the original (its
prefix and every member's sha256), the tool and the Selection must be the ones the
manifest and its pass lineage record. A different Selection, a changed member, or
a changed original or tool is refused by name, and nothing is rewritten: retained
output is never relabelled with a new original.

**The release config** (`resources/generators/eqtlgen-cis-pilot/release-pilot-10.yaml`)
is OGS-00001's Selection, by bare probe id: `layout: ragged`, `command:
build-ragged-besd`, the option `source-build: hg19` (passed to the command
verbatim) and no `tissue` option, which would name each Analysis
`<probe>::<tissue>`, `defaults.source_genome_build: GRCh37`, and one method tier,
`quantitative`: `stored_effect_scale: sd`, `original_sd_method:
declared_standardised` (the effects are z-standardised, so the SD is 1 by
construction; the resolver reports `scale_already_declared` and `original_sd`
stays blank, #300), `sample_size_kind: variant_level`. The release names no reader:
`build-ragged-besd` reads BESD, so the resolver's reader is `opengwasdb.besd`
(`candidate_workflow.COMMAND_READER_CAPABILITY`). The source is hg19 and the
reference GRCh38, so the resolver needs a liftover chain, which the release
config names as a Reference Resource (#292).

**Verification** is of the member files, not the prefix: see the [release metadata schema](../release-metadata-schema.md#besd-file-sets) for the one definition of a BESD file set's identity and how preflight and the record check hold it.

### QTL studies published as per-chromosome BESD files

`src/manifest_generation/providers/besd/` has eight modules for QTL studies
published as BESD files, usually one file set per chromosome, as SMR's are (BrainMeta v2, the first user:
`resources/generators/brainmeta-cis-eqtl/README.md` has its commands).

- **`acquire`** joins the file sets into the one `build-ragged-besd` reads and writes the
  Acquisition Manifest. Every `.epi` and `.esi` line, beta and SE is the original's; only
  the SNP indices move. A probe with no associations is left out and named in the pass
  lineage, and comment lines are not copied. A probe's lineage is the chromosome file set it came from. A probe
  in two files, a file that is not SPARSE_FILE_TYPE_3 and one its own counts do not fill
  are refused. An existing output is never rewritten, and a refused join leaves none.
- **`published_values`** puts a study's published betas and SEs into its GRCh38 per-chromosome
  file sets, before `acquire`. A BESD file SMR made from text has SEs worked out from the P
  values, which are too large for strong associations where the P came from a t-test, so a
  file set is compared with its source first. The published GRCh37 table is lifted here, and
  an association with no published match at its position and alleles is left out and
  counted. It also writes each probe's published sample size.
- **`gtex_values`** does the same for a GTEx v10 tissue, from GTEx's per-chromosome Parquet
  files. It writes a new file set from the published rows and checks the given one against
  them: a beta, allele frequency or variant that differs for any other reason than the two
  known faults stops it. The faults are SEs worked out from P values, and round positions
  (`1.6e+07`) read back as one digit, which also lost associations. Both are put right, and
  a published row with no SE is left out. GTEx's `variant_id` names the reference allele, so
  the indel table comes from it. The counts are in `<out>.published-values.yaml`.
- **`interval_values`** writes a whole file set from the INTERVAL blood RNA study's own
  tables, eQTL or sQTL, and reads no BESD copy of them. The study's effect allele is usually
  GRCh38's reference allele, so `<out>.indel-declared.tsv.gz` names it as each indel's, for
  `indel_directions` to check. An insertion and a deletion of the same bases at one place
  are both left out, because an indel table cannot tell them apart, and so is a row with no
  SE. The counts are in `<out>.published-values.yaml`.
- **`source_metadata_adapter`** writes the Source Metadata Table from the `.epi`, one row
  per Ensembl gene. The Analysis id is the probe as the file spells it, with any version;
  the target gene is unversioned; the label is the `.epi`'s gene symbol. The tissue and
  publication are the operator's statements, the same on every row. So is the sample size,
  unless `--sample-size-table` gives each probe its published one. With `--introns`, the
  study's table of its LeafCutter introns, each Analysis is an intron and not a gene.
- **`indel_references`** writes the table `build-ragged-besd --indel-references` reads
  (opengwasdb ADR 0129). A BESD file does not say which allele of an indel is the
  reference, so each indel is read both ways on GRCh38. The reading kept is the one that is
  a common variant of the study's population, or else the one whose LD panel frequency
  matches the `.esi`'s. An indel is left out where neither settles it, where the two
  disagree, where the chosen variant's panel frequency is more than 0.2 away, and where only
  the genome sequence would settle it. It is also left out where the chosen reference allele
  is not the source build's own sequence. A GRCh38 file set is read with `--source-build GRCh38`, with no lift. The counts are in `<table>.provenance.yaml`, and each
  indel left out, with the reason, in `<table>.unsettled.tsv.gz`.
- **`indel_directions`** is for a study whose own tables say which allele is the reference, but
  which imputed on GRCh37, whose reference allele is sometimes GRCh38's other one. It sets
  the study's declaration against the table `indel_references` writes, and then against the
  reading to which dbSNP gives the study's rsid. Either turns the declaration round. An
  indel whose evidence conflicts is left out, and where neither says anything the
  declaration stands. The counts are in `<table>.provenance.yaml`.
- **`file_sets`** takes the place of `acquire` and `source_metadata_adapter` for a study with one
  file set a tissue, which the engine builds into one Store without joining them
  ([release metadata schema](../release-metadata-schema.md#several-besd-file-sets)). It reads the
  table the release config names and a table of each tissue's sample size, and writes both
  connectors: an Analysis is a gene in a tissue, `<probe><separator><tissue>`. Each file set must be
  named for its tissue, because a BESD file does not say which it is of. The lineage of a
  file set that `gtex_values` corrected is taken from its `<prefix>.published-values.yaml`,
  which must still describe the file set and its indel table. The pass lineage has every
  member's checksum, and each indel table's.

## Selection

A release config declares exactly one form in its `selection` block:

```yaml
selection:
  all: true                        # every row of the Source Metadata Table
```

```yaml
selection:
  analyses: [GCST000028, GCST90006908]   # an explicit list
```

```yaml
selection:
  where:                           # a rule: AND over canonical columns
    store_key: hybrid__European    #   a value is equality
    study_design: [quantitative, case-control]   # a list is membership
```

Any form may also carry `expect_rows: N`, the Selection's intended size. It is
a bound, not a filter: `freeze` refuses a Selection that takes a different
number of rows, by name, and preflight re-checks the frozen inventory against
it. It is recorded in the provenance with the rule, so a changed bound is a
reviewed re-freeze under a new snapshot id (#290).

Rule values are strings or integers, compared with the cell's text; a blank
cell matches nothing. A rule column must be canonical and carried by the table.
Refused: a list naming an Analysis the table does not intend or naming one
twice, a Selection that selects nothing, two forms at once, and an empty
Selection. There is no negation, range or OR: anything a rule cannot say is
said with a list.

**The legacy grammar.** Today's generator configs carry a `selection` block in
an older grammar (`store_key`, `ancestry_group`, `study_design`,
`n_analyses`, `mode`, `pubmed_id`, `binary_count`, `probe_ids`,
`fail_if_target_unresolved`). It is recognised and refused by name, never read
as a rule: #287 migrates every release config to the forms above.

## Freeze

```sh
python3 -m manifest_generation.freeze \
  --source-metadata-table T --acquisition-manifest M \
  --selection CONFIG --snapshot-id ID --source-collection-id C --out-dir DIR
```

reads only the two connector files and the Selection. It lists no directory
and opens no source file, so an unrecorded file on disk changes nothing. It
fails (`ReconciliationError`) on:

- a selected Analysis with no Acquisition Manifest row -- no file and no
  recorded reason there is none;
- an Acquisition Manifest row no Analysis in the table claims;

and a duplicate Analysis or file is refused when either connector loads.

A selected Analysis whose row has a non-ready `status` is an **explained
absence**: it stays in the inventory as a non-ready row with its `error`, as
every Source Inventory has kept unavailable inputs, and never becomes a release
member. A row claimed by an Analysis the Selection leaves out is counted, not
frozen.

It writes four files into `DIR` and never overwrites any of them -- a
re-freeze is a new snapshot id:

| File | Content |
|---|---|
| `ID.tsv` | The Source Inventory: one row per selected Analysis, sorted by `analysis_id`, in the inventory columns. `publication_pmid`, `trait`, `study_design` and `sample_size` come from the table, the rest from the manifest. |
| `ID.source-metadata.tsv` | The frozen Source Metadata Table: the selected rows, verbatim, in the original's columns. |
| `ID.acquisition-manifest.tsv` | The frozen Acquisition Manifest: the selected Analyses' rows, verbatim, in the original's columns. |
| `ID.meta.yaml` | The provenance, written last. |

Later generation reads the frozen connectors, never the originals:
`freeze.load_frozen_connectors(ID.meta.yaml)` checks each against its recorded
sha256 and loads it, and the frozen files alone reproduce the inventory.

### Provenance

The sidecar keeps the counts preflight re-checks, computed by
`source_inventory.inventory_counts` for both freezes, and records:

| Key | Description |
|---|---|
| `snapshot_id`, `source_collection_id`, `frozen_at` | Identity. |
| `frozen_by` | `manifest_generation.freeze`. |
| `selection` | The Selection declaration, as written in the release config. |
| `rows`, `readiness_counts`, `ready_rows`, `ready_bytes`, `study_design_counts`, `ready_study_design_counts`, `duplicate_content_groups` | The inventory's counts. Duplicate-content groups -- ready Analyses whose files share one sha256 -- are reported for review, never collapsed. |
| `inventory_tsv_sha256` | Binds the sidecar to `ID.tsv`. |
| `source_metadata_table.frozen` | `path` (relative to the sidecar), `sha256`, `bytes`, `rows` of the frozen table. |
| `source_metadata_table.original` | `path`, `sha256`, `bytes`, `rows` of the table freeze read. A `path` inside the checkout is recorded relative to it, so a committed snapshot names the same file in every checkout (`freeze.recorded_path`, #300); any other is absolute. |
| `acquisition_manifest.frozen` | The same, for the frozen manifest. |
| `acquisition_manifest.original` | `path`, `sha256`, `bytes`, `rows`, `readiness_counts` of the manifest freeze read, and `pass_lineage`: the `path` and `sha256` of its pass lineage, or null when it has none. |
| `acquisition_manifest.unselected_entries` | Rows claimed by Analyses the Selection leaves out. |
| `lineage` | One entry per selected reformatted file: `analysis_id` and its lineage. Analyses that share a BESD file set have one entry between them: `file_set`, how many `analyses`, and the lineage. |

A release config drives this freeze (`pixi run inventory-freeze --config
<release config>`, or the candidate entry point's `freeze` stage, #287): it
freezes the config's Selection into `source_collection.inventory.directory`
and, when the snapshot already exists, writes nothing and refuses one frozen
for another Source Collection or Selection. The candidate-table freeze this
replaced is gone (#287); the inventories it wrote stay as history. The ukb-b
reconciliation is recorded in `resources/generators/ukb-b/README.md` (#289).

Preflight (`pixi run preflight --config <release config>`) requires a ready
row's `location`, `bytes` and `sha256`. The Acquisition Manifest makes
`source_url` and the sidecar columns optional, so a ready row without a source
URL is a preflight warning (its `analyses.tsv` `source_url` is blank), and a
ready row with no recorded sidecar is counted, not failed. A recorded sidecar
must still exist, but preflight never opens it: the build is checked from the
Source Metadata Table's `source_genome_build`, which must be the release
config's default, and an Analysis declaring no build is counted (#347; a
source's adapter turns what its sidecar says into the canonical column).
Harmonisation is not a preflight requirement: the GWAS Catalog downloader gates
it at acquisition and records a failure as `metadata_rejected`.

### Preflighting several Selections together

`pixi run preflight --config A --config B ...` preflights each release config,
then checks that the Selections of their one Source Collection partition it:
they name the same collection, no Analysis is selected twice, and each
Selection's declared `expect_rows` matches its frozen inventory. The retired
dbGaP MVP partition proved exactly this for its five ancestry buckets (#290);
the check now follows the Selections rather than a written-out partition.

Completeness is proved against the collection, not against the Selections
(#290 review): the command reads the Source Collection's checksummed intent --
the whole-collection Source Metadata Table and Acquisition Manifest the frozen
snapshot's provenance records -- and fails, naming each one, on an Analysis no
Selection covers and on a selected Analysis the collection does not intend. An
`expect_rows` bound cannot see a row that has been added to the collection, and
a set of Selections that is merely disjoint is not a partition; a preflight
that cannot read those originals fails rather than reporting a partial result
as complete.

## Pilot prefixes

Pilot configs selected a deterministic prefix with `n_analyses`. The Selection
grammar has no such form: a migrated pilot writes the prefix out as an
`analyses` list ([release config](release-config.md#pilot-prefixes), #287).
