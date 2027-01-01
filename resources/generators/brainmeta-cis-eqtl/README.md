# BrainMeta v2 cis-eQTL (OGS-00034)

16,744 genes, one Analysis each, from the brain cortex cis-eQTL meta-analysis of Qi et al.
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
  --prefix $R/full --byte-genome $D/grch38/GRCh38.primary.bytes \
  --chain-file $D/liftover/hg19ToHg38.over.chain.gz \
  --common-variants $D/gnomad-v4-common-hg38-cpra/EUR-variants.cpra.txt.gz \
  --panel $D/panukb-hgdp1kgp-cpra-eur-ld-f22266a1/panel/EUR \
  --out $R/full.indel-references.tsv.gz --workers 22
```

The join has 16,744 probes, 11,630,972 SNPs and 283,666,305 associations, and takes 84 s.
The indel table takes 43 s on 22 processes and names 931,637 of 1,082,106 indels.

## Engine

The build needs opengwasdb v0.59.0 or later, for `--indel-references`. Resolution needs an
engine whose `resolve-analyses` reads a multi-base substitution in a lifted `.esi`:
25,764 of these SNPs are spelt that way.
