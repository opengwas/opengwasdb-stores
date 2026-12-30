- **`gwas-vcf-to-ssf` also lifts plain GRCh37 GWAS-SSF files (#647).** An
  authors' own `.tsv.gz` does not say which allele is the reference, so the
  engine drops its indels: 12% of a Zoodsma 2025 file's rows on chromosome 22. Each
  row is now held to the GRCh37 sequence, the few whose effect allele is the
  reference are turned round, and a file with more of them than `--max-lost` is
  refused. GWAS-VCF conversion is unchanged.
