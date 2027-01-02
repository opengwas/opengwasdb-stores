# GWAS Catalog region-filtered ragged releases

Release configs for GWAS Catalog collections that are too large to keep whole
and are filtered at acquisition to a region policy (#300): Chen et al. 2023's
plasma metabolome atlas and Sun et al. 2018's INTERVAL SomaScan pQTLs. They
replace the R `gwas-ssf-ragged` generator and its `metabolome-plasma-2023` and
`pqtl-interval-2018` configs; OGS-00006 and OGS-00007, which those built, keep
their recorded commands as history.

| Release config | Store Release built as | Region policy |
|---|---|---|
| `release-chen-2023-european.yaml` | OGS-00006 (1,400 Analyses) | `signals_only`: significant-trans flanks and suggestive leads |
| `release-sun-2018-pilot-10.yaml` | OGS-00007 (10 Analyses) | `cis_and_signals`: also a 1 Mb flank around each target gene |
| `release-qin-2022.yaml` | OGS-00036 (469 Analyses) | `signals_only`, and also 1 Mb around every P < 1e-5 row at MAF >= 1%, for later fine-mapping |
| `release-orru-2020.yaml` | OGS-00039 (731 Analyses, candidate) | The same policy as Qin; the sources are lifted from GRCh37 first (`lifted_originals`) |
| `release-sun-2018.yaml` | OGS-00040 (3,280 Analyses, candidate) | The same policy as Qin, and 1 Mb around the protein's gene; the sources share one GRCh37 variant list, lifted once (`shared_variants`). OGS-00007 was a trial of its first 10 |
| `release-shin-2014.yaml` | OGS-00041 (486 Analyses, candidate) | The same policy as Qin; EBI's harmonised copies, because the authors' files are on NCBI36 |

Both keep the QC panel (`qc-panel-hg38`), so Analysis Resolution can measure
ancestry and phenotype SD from the filtered rows.

## Connectors

`connectors/` holds the connector files this checkout writes for these
releases; the GWAS Catalog's whole Source Metadata Table is read-only on
`/data/opengwasdb/raw/ebi-gwas-catalog/connectors/2026-10-20/`.

| File | Written by |
|---|---|
| `sun-2018-full.source-metadata.tsv` | `python3 -m manifest_generation.providers.gwas_catalog.somascan_targets --source-metadata-table /data/opengwasdb/raw/ebi-gwas-catalog/connectors/2026-10-20/gwas-catalog-ssf.source-metadata.tsv --analysis-targets resources/reference-resources/somascan/sun-2018-analysis-targets.tsv --somascan-targets resources/reference-resources/somascan/somascan-targets.tsv --out ...`: the 3,283 Sun Analyses with their target annotation |
| `sun-2018.source-metadata.tsv` | The same table as the pilot's frozen inventory read it on 21 October 2026, before the target of GCST90241737 (laminin) was set to unresolved. Only `release-sun-2018-pilot-10.yaml` names it |
| `chen-2023-european.acquisition-manifest.tsv` | `python3 -m manifest_generation.providers.gwas_catalog.legacy_ragged_acquisition OGS-00006 --out ...` |
| `sun-2018-pilot-10.acquisition-manifest.tsv`, with its `.sparse-regions.tsv`, `.filter-summary.tsv` and `.meta.yaml` | `python3 -m manifest_generation.region_filtered_acquisition`, below |
| `sun-2018-pilot-10.originals.acquisition-manifest.tsv` | Sun's 10 originals in `/data/opengwasdb/raw/ebi-sun-pqtl-10/`, which it read and kept |

Chen's Acquisition Manifest lists the files the R generator filtered, as they
are, with lineage from OGS-00006's `filter_summary.tsv`: the originals were
deleted after filtering, so they cannot be acquired afresh. 198 of the files
were re-materialised on 15 Sep 2026; `ogs-00006-rematerialised-2026-09-15.tsv`
is the reviewed list of them, each by its recorded and on-disk sha256, and any
other difference is refused. Reviewed by counting: each file's rows, less the
rows sharing a recorded suggestive lead's position and id beyond the first,
are exactly R's `retained_rows` (225 sibling rows over the 198); the 16 whose
originals survive in `/data/opengwasdb/raw/ebi-chen-10/` were also re-filtered
row for row. Its run record (`.meta.yaml`) checksums the list and OGS-00006's
`sparse_regions.tsv` and `filter_summary.tsv`, which a regenerated candidate
carries unchanged. Sun's files were acquired to its policy by the shared region filter, which
keeps the QC panel R never kept for Sun. The originals in
`/data/opengwasdb/raw/ebi-sun-pqtl-10/` are OGS-00007's, so the filter only
read them, in place, and kept them (`--keep-originals`):
`sun-2018-pilot-10.originals.acquisition-manifest.tsv` records each one there,
with its size and sha256, and the lineage names it.

```sh
pixi run python3 -m manifest_generation.region_filtered_acquisition \
  --config resources/generators/gwas-catalog-ragged/release-sun-2018-pilot-10.yaml \
  --originals resources/generators/gwas-catalog-ragged/connectors/sun-2018-pilot-10.originals.acquisition-manifest.tsv \
  --out-dir /data/opengwasdb/raw/ebi-sun-pqtl-10/filtered-qc-2026-10-21 \
  --out resources/generators/gwas-catalog-ragged/connectors/sun-2018-pilot-10.acquisition-manifest.tsv \
  --workers 4 --keep-originals
```

The directory was then made read-only. Each file keeps exactly the rows R's
filter kept for OGS-00007, plus the QC-panel rows, and its cis, trans and lead
regions equal OGS-00007's `sparse_regions.tsv`.

Qin's originals come from EBI with `download_originals`, which holds each to EBI's own
checksum, and are then filtered:

```sh
pixi run python3 -m manifest_generation.providers.gwas_catalog.download_originals \
  --source-metadata-table /data/opengwasdb/raw/ebi-gwas-catalog/connectors/2026-10-20/gwas-catalog-ssf.source-metadata.tsv \
  --store-key ragged__pmid-35115689__European --pattern '{id}_buildGRCh38\.tsv\.gz' \
  --out-dir /data/opengwasdb/raw/ebi-legacy-ragged \
  --out resources/generators/gwas-catalog-ragged/connectors/qin-2022.originals.acquisition-manifest.tsv
pixi run python3 -m manifest_generation.region_filtered_acquisition \
  --config resources/generators/gwas-catalog-ragged/release-qin-2022.yaml \
  --originals resources/generators/gwas-catalog-ragged/connectors/qin-2022.originals.acquisition-manifest.tsv \
  --out-dir /data/opengwasdb/raw/ebi-legacy-ragged/filtered/qin-2022 \
  --out resources/generators/gwas-catalog-ragged/connectors/qin-2022.acquisition-manifest.tsv \
  --workers 32 --keep-originals
```

Orru et al. 2020 is on GRCh37, so its originals are downloaded in the same way (`--pattern
'{id}_buildGRCh37\.tsv\.gz'`), then lifted, and the lifted files are filtered:

```bash
pixi run -e gwas-vcf gwas-vcf-to-ssf --max-coded-alleles 0.12 --jobs 10 \
  --grch37 /data/opengwasdb/reference/grch37/GRCh37.primary.fa \
  --grch38 /data/opengwasdb/reference/grch38/GRCh38.primary.fa.gz \
  --chain /data/opengwasdb/reference/liftover/hg19ToHg38.over.chain.gz \
  --out-dir /data/opengwasdb/raw/ebi-legacy-ragged/grch38/orru-2020 <the 731 originals>
pixi run python3 -m manifest_generation.lifted_originals \
  --originals resources/generators/gwas-catalog-ragged/connectors/orru-2020.originals.acquisition-manifest.tsv \
  --lifted-dir /data/opengwasdb/raw/ebi-legacy-ragged/grch38/orru-2020 \
  --out resources/generators/gwas-catalog-ragged/connectors/orru-2020.lifted.acquisition-manifest.tsv
```

The filter then reads `orru-2020.lifted.acquisition-manifest.tsv` as its `--originals`.

Shin et al. 2014 is filtered from EBI's harmonised files, which `download_originals` checks
with `--pattern '{id}\.h\.tsv\.gz' --subdirectory harmonised/`.

Sun et al. 2018's 3,283 GRCh37 files list the same variants without frequencies. Their
originals are downloaded with `--pattern '{id}_GRCh37\.tsv\.gz'`, and the list is lifted
once by the four commands in `manifest_generation.shared_variants`. `lifted_originals` and
the filter then follow as for Orru. `sun-2018-direction-checks.tsv` holds the comparison of
each Analysis with an independent study of the same protein, where there is one.

## Generate a candidate

```sh
pixi run generate-candidate <store-id> \
  --config resources/generators/gwas-catalog-ragged/release-chen-2023-european.yaml --cores 32
```

OGS-00006 and OGS-00007 are `built`, so a regeneration emits into a temporary
`--registry-root` for comparison; a new release of either needs a new Store
Release id.

## The phenotype SD every builder applies (opengwasdb#366)

From opengwasdb ADR 0084, one seam standardises every builder's standard errors:
an Analysis whose `original_sd_method` carries an SD magnitude
(`source_provided`, `estimated_from_source_maf`, `estimated_from_reference_maf`,
`estimated_from_beta_distribution`) has each SE divided by its `original_sd`
before the association is encoded, in `build-ragged-ssf` and `build-ragged-besd`
as in the Dense and Hybrid builders, and the Ragged `analyses.tsv` records that
`original_sd` (`build-ragged-ssf` used to write a blank one). `validate` fails a
Release whose rescaling method has a blank, non-finite or non-positive
`original_sd` (`analyses.original_sd_recorded`). A second rule, `analyses.sd_scale_standardised`, fails a Store with `stored_effect_scale=sd` and no rescaling or `declared_standardised` method; it fails none of the published Stores, while `original_sd_recorded` fails exactly the four below.

OGS-00006, OGS-00024, OGS-00025 and OGS-00026 (4,443 Analyses, all
`estimated_from_source_maf`, SDs 0.64 to 1.04) were built before it. They hold
their source's own standard errors beside a blank `original_sd`, so `validate`
fails them until they are rebuilt or repaired (stores#486).

## The stored effect scale is a row's own

`build-ragged-ssf` no longer takes `--stored-effect-scale`: each manifest row
declares its `stored_effect_scale`, and a row with none, or an unknown one, is
refused. OGS-00006, -00007, -00024, -00025 and -00026 declare `sd` on every row
(1,400, 10, 1,034, 1,038 and 971 rows), which is what the option used to give, so
their Build Recipes drop it (`options: {}`) and no row changes. A recipe that
still names it would plan a flag the engine does not have, and the engine would
refuse the command as an unknown option; the plan test parses every planned argv
against the pinned CLI. Every builder also refuses an `sd` row whose
`original_sd_method` is neither a rescaling method nor `declared_standardised`.
