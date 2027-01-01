# BrainMeta v2 cis-eQTL (OGS-00034)

16,743 genes, one Analysis each, from the brain cortex cis-eQTL meta-analysis of Qi et al.
2022 (PMID 35982161): 2,443 people of European ancestry. The release config is
`release-full.yaml`. The Store is embargoed, because no redistribution terms have been found.

## Inputs, in the order they were written

`R=/data/opengwasdb/raw/brainmeta/cis-eqtl` and `D=/data/opengwasdb/reference`. Nothing here
is ever overwritten.

```sh
python3 -m manifest_generation.providers.besd.acquire \
  --source-pattern '/data/opengwasdb/raw/gpmap-ragged/hg37/BrainMeta-cis-eQTL/chr{}' \
  --chromosomes 1-22 --out-prefix $R/full \
  --source-url https://yanglab.westlake.edu.cn/data/brainmeta \
  --out connectors/brainmeta-cis-eqtl.acquisition-manifest.tsv

python3 -m manifest_generation.providers.besd.source_metadata_adapter \
  --prefix $R/full --sample-size 2443 --tissue brain_cortex \
  --first-author Qi --publication-pmid 35982161 \
  --out connectors/brainmeta-cis-eqtl.source-metadata.tsv

python3 -m manifest_generation.providers.besd.indel_references \
  --prefix $R/full --source-fasta $D/grch37/GRCh37.primary.fa \
  --byte-genome $D/grch38/GRCh38.primary.bytes \
  --chain-file $D/liftover/hg19ToHg38.over.chain.gz \
  --common-variants $D/gnomad-v4-common-hg38-cpra/EUR-variants.cpra.txt.gz \
  --panel $D/panukb-hgdp1kgp-cpra-eur-ld-f22266a1/panel/EUR \
  --out $R/full.indel-references.tsv.gz --workers 22
```

The join has 16,743 probes, 11,630,972 SNPs and 283,666,305 associations, and takes about a
minute. It leaves out ENSG00000203438.1, a probe with no associations. The indel table takes
40 s on 22 processes and names 931,635 of the 1,082,106 indels spelt in A, C, G and T; the
other 122,935 rows of unequal length have the allele `*` and are not read. Two chosen readings were refused because GRCh37 does not
have their reference allele. The build records the table's sha256 in the Store's provenance:
compare it with the one in the release config's notes before accepting the Store.

## What the build left out

The Store holds 268,908,033 of the 283,666,305 source associations. The build's Admission
record accounts for all 14,758,272 others:

| Reason | Associations |
|---|---:|
| The allele is `*` | 9,312,770 |
| Indel whose reference allele is not settled | 3,881,007 |
| The lifted position disagrees with dbSNP's for the rsID | 735,486 |
| Lifted off the primary assembly | 436,830 |
| No place on the Store's variant axis, such as a failed lift | 314,929 |
| Two source variants lift to one | 75,008 |
| Neither allele matches GRCh38 | 2,242 |

## Standard errors of strong signals

Some BESD files have standard errors that are too large at high |z|. These do not, on ten
chromosomes checked (1, 2, 3, 6, 11, 12, 17, 19, 21 and 22). The check compares a strong
signal's error with the same SNP's error in genes where it has no effect. For SNPs with a high
effective sample size, the median error in each band of variance explained is close to what a
regression gives, mostly within 2%. The file does not show how the authors computed the errors.

Among associations that explain more than 30% of the variance, those with an error at least 12%
above that expectation number 36,919 on chromosome 17 and 2,897 on chromosome 6. Nearly all
the first are in the 17q21.31 inversion (GRCh37 43 to 45.5 Mb), and at least half the second
are near HLA. The cause is not known, and the values
are the source's own. Treat fine-mapping there with care.

## Engine

The build needs opengwasdb v0.59.0 or later, for `--indel-references`. Resolution needs an
engine whose `resolve-analyses` reads a multi-base substitution in a lifted `.esi`:
25,764 of these SNPs are spelt that way.

The Store was resolved and built with v0.59.2. `pixi.lock` on `main` can name an older engine,
because a move of the pin has its own review. To run any of this again, use a checkout whose
lock names v0.59.2 or later: commit `cd3ca87c` of this repository has one.
