- **GWAS-SSF files that report no allele frequency can be given the LD panel's** (#640). `pixi run -e
  gwas-vcf panel-frequency` writes a copy of each file with `effect_allele_frequency` filled in by
  variant and allele, and a `frequency_source` column that says where each came from, so nothing takes it
  for the study's. A study that reports its own frequency is refused; one that does so under another
  column name takes that column, from the reviewed `frequency-columns.tsv`. SNPs an older GWAS Catalog
  file gives on the reverse strand are put on the forward strand. It writes files only: no Store or
  bundle changes.
