- **GRCh37 GWAS-VCF files can be converted to GRCh38 GWAS-SSF**, the first step of bringing the
  legacy ieu-a and ieu-b batches into the ancestry Hybrids. `pixi run -e gwas-vcf gwas-vcf-to-ssf`
  lifts with `bcftools +liftover`, carries each statistic as the text its source wrote, and lists every
  row with no GRCh38 identity with its reason. It writes files only: it changes no Store or bundle.
