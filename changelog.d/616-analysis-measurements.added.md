- **The Analysis Catalog carries the five Store-built per-Analysis measurements
  needed by the API and local Sources (issue #616).** It reads each built
  Store's `analyses.tsv` once, preserves missing or inapplicable values as
  `NULL`, refuses malformed measurements, and hashes the tables into the
  Catalog version so their changes cannot be hidden by a cached build.
