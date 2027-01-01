# INTERVAL whole-blood eQTLs and sQTLs, Tokolyi et al. 2025

Two Stores from one study (PMID 40038547): 4,732 English blood donors of European ancestry,
CC BY 4.0. The eQTL Store has 19,166 genes, the sQTL Store 111,890 introns, one Analysis each.
The release configs are `release-full.yaml` here and in `../interval-blood-cis-sqtl`.

## Inputs, in the order they were written

`R=/data/opengwasdb/raw/interval-rnaseq`. Nothing here is ever overwritten. Run from the repository
root, in `pixi shell`, with `TMPDIR` set to a folder that has room. Once with
`S=eQTL L=cis-eqtl`, and once with `S=sQTL L=cis-sqtl` and the `--introns` line.

```sh
# The study's files, from https://ftp.sanger.ac.uk/pub/project/humgen/summary_statistics/INTERVAL_RNA-seq/cis
# (also Zenodo record 10354433), unpacked into $R/source:
#   ff8f177235982917135e684bb249f8cf  INTERVAL_eQTL_summary_statistics.tar.gz
#   5f7f040d8f7be80b0f78e445781b4eae  INTERVAL_sQTL_summary_statistics.tar.gz
T=$R/source/INTERVAL_${S}_summary_statistics C=resources/generators/interval-blood-$L/connectors

PYTHONPATH=src python3 -m manifest_generation.providers.besd.interval_values --workers 8 \
  --published-pattern "$T/INTERVAL_${S}_nominal_chr{}.tsv" \
  --summary $T/INTERVAL_${S}_phenotype_summary.tsv --sample-size 4732 --out $R/published-values/$L

PYTHONPATH=src python3 -m manifest_generation.providers.besd.acquire \
  --source-pattern "$R/published-values/$L{}" --chromosomes '' --out-prefix $R/$L \
  --source-url https://zenodo.org/records/10354433 --out $C/interval-blood-$L.acquisition-manifest.tsv

PYTHONPATH=src python3 -m manifest_generation.providers.besd.source_metadata_adapter \
  --prefix $R/$L --sample-size 4732 --tissue whole_blood --first-author Tokolyi \
  --publication-pmid 40038547 --out $C/interval-blood-$L.source-metadata.tsv \
  --introns $T/INTERVAL_sQTL_phenotype_summary.tsv   # the sQTLs only
```

`$R/published-values/<set>.published-values.yaml` has the counts for each chromosome.

| | eQTL | sQTL |
|---|---|---|
| Published rows | 118,389,538 | 344,062,757 |
| Left out: no SE | 1 | 5 |
| Left out: an insertion and a deletion of the same bases at one place | 2,214 | 11,152 |
| In the file set | 118,387,323 | 344,051,600 |

Both file sets were read back with separate code and joined to the study's tables by phenotype,
position and alleles: every beta, SE and frequency is the published one.

## What was checked about the study's tables

- **Alleles.** The effect allele is GRCh38's base at 7,210,898 of 7,216,318 single-letter eQTL
  variants (99.92%) and 5,763,023 of 5,766,316 sQTL ones; the other allele is at 922 and 485. The
  indel table takes the effect allele as the reference for the same reason. Of the indels where
  GRCh38 fits one allele only, that is the effect allele at 62,583 of 62,677 and 50,753 of 50,838.
- **Direction.** Against GTEx v10 whole blood on chromosome 22, 99.2% of 19,273 associations
  strong in both go the same way, and the allele frequencies correlate at 0.998.
- **gpmap's copy.** Its effects and frequencies are the published ones. 1,308,497 eQTL and 1,245,438
  sQTL standard errors are more than 1% too large, at most 3.7%. It has none of the 6,969 associations of gene
  ENSG00000134020, whose position, 23,000,000, it reads as 2. It also lacks most associations of six
  variants at such round positions, in each set.

## Engine

The build needs opengwasdb v0.59.0 or later, for `--indel-references`. `pixi.lock` on `main` can name
an older one, because a move of the pin has its own review. Use a checkout whose lock names
v0.59.2 or later: commit `cd3ca87c` of this repository has one.
