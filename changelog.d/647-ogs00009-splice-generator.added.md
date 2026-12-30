- **OGS-00009's Increment is rendered from a reviewed table (#647, ADR 0046).**
  `manifest_generation.providers.ukb_b.increment` reads
  `resources/generators/ukb-b/splice-0001/analyses.tsv`: 1,126 studies from the
  data sets the owner admitted (legacy ukb-a and ukb-d, Mbatchou 2021, Zoodsma
  2025), each with its file, counts, scale and frequency floor. Every prepared
  file is followed back by checksum to its source, a rescaled file must have
  used the row's own case counts, and the resolver must find its frequencies on
  the right allele, its effects in agreement with its p-values and its ancestry
  European. A study with borrowed frequencies needs a reviewed direction check
  of its file instead (`direction-checks.tsv`). A study that fails stops the render. 356 GWAS Catalog licence rows
  are added. Nothing is built or published by this.
