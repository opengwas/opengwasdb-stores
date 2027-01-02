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

# Which allele of each indel is GRCh38's.
D=/data/opengwasdb/reference V=$R/published-values/$L
PYTHONPATH=src python3 -m manifest_generation.providers.besd.indel_references --source-build GRCh38 \
  --prefix $V --byte-genome $D/grch38/GRCh38.primary.bytes --workers 16 \
  --common-variants $D/gnomad-v4-common-hg38-cpra/EUR-variants.cpra.txt.gz \
  --panel $D/panukb-hgdp1kgp-cpra-eur-ld-f22266a1/panel/EUR --out $V.indel-evidence.tsv.gz
PYTHONPATH=src python3 -m manifest_generation.providers.besd.indel_directions \
  --declared $V.indel-declared.tsv.gz --evidence $V.indel-evidence.tsv.gz \
  --dbsnp $D/dbsnp/157/derived/cpra-rsids-v4b --out $V.indel-references.tsv.gz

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
position and alleles: every beta, SE and frequency is the published one. Writing took 19 and 57
seconds (48 and 98 on a busy server) and at most 15 and 31 GiB of memory over all its processes; each other step, under 25
seconds and 12 GiB. A Store has slightly fewer associations than its file set, because the build
drops variants whose alleles GRCh38 does not bear out.

## What was checked about the study's tables

- **Alleles.** The effect allele is GRCh38's base at 7,210,898 of 7,216,318 single-letter eQTL
  variants (99.92%) and 5,763,023 of 5,766,316 sQTL ones; the other allele is at 922 and 485.
- **Indels.** The same rule holds for nearly every indel, but the sequence cannot show where it
  fails: in a repeat both alleles fit. Two sources can, and they agree with each other: of the
  eQTL indels that gnomAD and the LD panel settle as the study has them, dbSNP gives the study's
  own rsid to that reading at 297,728 and to the reverse at 2.

  | Settled by | eQTL | turned round | sQTL | turned round |
  |---|---|---|---|---|
  | a known variant at the study's frequency | 648,689 | 347 | 522,886 | 301 |
  | the study's rsid in dbSNP | 6,952 | 11 | 5,667 | 11 |
  | no evidence either way: as the study has it | 5,162 | | 4,263 | |
  | left out: the evidence conflicts | 725 | | 666 | |
- **Direction.** Against GTEx v10 whole blood on chromosome 22, 99.2% of 19,273 associations
  strong in both go the same way, and the allele frequencies correlate at 0.998.
- **gpmap's copy.** Its effects and frequencies are the published ones. 1,308,497 eQTL and 1,245,438
  sQTL standard errors are more than 1% too large, at most 3.7%. It has none of the 6,969 associations of gene
  ENSG00000134020, whose position, 23,000,000, it reads as 2. It also lacks most associations of six
  variants at such round positions, in each set.

## What was built

`pixi run release` on 2 January 2027. OGS-00038 was built with opengwasdb 0.59.2 and OGS-00037 with
0.60.0: a step of 0.59.2 takes over an hour for 111,890 Analyses, because it lists one folder again
for each of them, and 0.60.0 lists it once. OGS-00037's validation warns that its candidate was resolved with 0.59.2.
Between the two versions the code that reads a BESD file set changed only in speed.

| | OGS-00038, eQTL | OGS-00037, sQTL |
|---|---|---|
| Time | 19 minutes | 11 minutes |
| Size | 1.5 GB | 3.0 GB |
| In the file set | 118,387,323 | 344,051,600 |
| Neither allele is GRCh38's | 43,315 | 125,574 |
| Left out of the indel table: conflicting evidence | 21,789 | 53,378 |
| The indel's reference allele does not fit GRCh38 | 5,351 | 16,520 |
| `off_axis` | 5,898 | 17,382 |
| In the Store | 118,310,970 | 343,838,746 |

Every association was then read back through the engine and compared with the study's tables, each
published variant given GRCh38's alleles, trimmed and left-aligned by separate code. Each one
agrees with a published row: the z within 0.001 (or 0.1% where z is above 1), the SE within the step it is
stored at (0.4% for OGS-00038, half precision for OGS-00037), and the frequency within 0.00001.
A z too small for its step is stored as 0. In repeats, 105 eQTL and 368 sQTL associations could be
joined to more than one published spelling of a variant; the values show which one each is.
A separate check found every stored indel in the direction of the final indel table.

## Engine

The build needs opengwasdb v0.59.0 or later, for `--indel-references`. `pixi.lock` on `main` can name
an older one, because a move of the pin has its own review. Use a checkout whose lock names
v0.59.2 or later: commit `cd3ca87c` of this repository has one.
