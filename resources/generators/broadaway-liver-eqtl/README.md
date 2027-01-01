# Liver eQTLs, Broadaway et al. 2024

19,021 genes, one Analysis each, from the liver cis-eQTL meta-analysis of Broadaway et al.
2024 (PMID 39173627): up to 1,183 people of European ancestry in four studies. The data are
CC BY 4.0. The release config is `release-full.yaml`.

## Inputs, in the order they were written

`R=/data/opengwasdb/raw/broadaway-liver` and `D=/data/opengwasdb/reference`. Nothing here is
ever overwritten. They were made on ieu-p1, where gpmap's files are.

```sh
# The authors' file, from https://mohlke.web.unc.edu/data/ (also Zenodo record 20433104),
# md5 f1fb76a91fe351fa965fd6859c2d291f, unpacked into $R/source/tsv.

python3 -m manifest_generation.providers.besd.published_values \
  --source-pattern '/data/opengwasdb/raw/gpmap-ragged/hg38/Broadaway-eQTL/Liver-chr{}' \
  --published-pattern $R/source/tsv/'chr{}_marginal_summary_results.tsv' \
  --chain-file $D/liftover/hg19ToHg38.over.chain.gz --out-dir $R/published-values --workers 11

python3 -m manifest_generation.providers.besd.acquire \
  --source-pattern $R/published-values/'Liver-chr{}' --chromosomes 1-22 --out-prefix $R/full \
  --source-url https://zenodo.org/records/20433104 \
  --out connectors/broadaway-liver-eqtl.acquisition-manifest.tsv

python3 -m manifest_generation.providers.besd.source_metadata_adapter \
  --prefix $R/full --sample-size-table $R/published-values/sample-sizes.tsv --tissue liver \
  --first-author Broadaway --publication-pmid 39173627 \
  --out connectors/broadaway-liver-eqtl.source-metadata.tsv

python3 -m manifest_generation.providers.besd.indel_references --source-build GRCh38 \
  --prefix $R/full --byte-genome $D/grch38/GRCh38.primary.bytes \
  --common-variants $D/gnomad-v4-common-hg38-cpra/EUR-variants.cpra.txt.gz \
  --panel $D/panukb-hgdp1kgp-cpra-eur-ld-f22266a1/panel/EUR \
  --out $R/full.indel-references.tsv.gz --workers 22
```

gpmap's SEs are not the published ones: 826,523 associations were more than 1% out, the worst
57%, all too large. `$R/published-values/published-values.yaml` has the counts for each
chromosome. 117,310 associations (0.1%) are left out, because the lift here puts no published
variant of that gene where gpmap has it, or puts another one there.
