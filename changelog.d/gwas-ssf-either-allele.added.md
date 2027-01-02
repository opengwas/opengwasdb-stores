- **GRCh37 files whose effect allele may be either one** convert to GRCh38 with
  `gwas_vcf_to_ssf --effect-either-allele`: the reference sequence says which way round each
  single-base variant is, and an indel that fits both ways is listed as lost. Unzipped `.tsv`
  files are read, and blank alleles count as coded ones.
