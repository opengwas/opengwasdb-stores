# Blocks checked for gaps in coverage

`blocks.tsv` lists the 1 Mb blocks of chromosomes 1 to 22 (GRCh38) in which the Analysis Catalog looks for Analyses
with almost no observed associations (`src/analysis_catalog/coverage.py`). `start_mb` is where a block starts, in Mb;
`share` is its usual share of an Analysis's observed associations on those chromosomes.

It was made on 1 January 2027 from the ten genome-wide Stores then live (OGS-00009, OGS-00011 to OGS-00017,
OGS-00032 and OGS-00033). A block is listed when:

- in at least 7 of the 10, 90% or more of the Analyses with 2 million or more observed associations hold some there,
  and the median one holds 200 or more; and
- it does not touch a centromere (`acen`), variable heterochromatin (`gvar`) or an acrocentric stalk (`stalk`) in
  UCSC's hg38 `cytoBand` table.

`share` is the median of those Stores' medians. Changing
which blocks are listed makes every Store's counts out of date, so the next `pixi run silhouettes` reads them all
again. Changing a share does not: shares are applied when the Catalog is built.
