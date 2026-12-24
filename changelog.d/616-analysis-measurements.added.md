- **The Analysis Catalog carries the five Store-built per-Analysis measurements
  needed by the API and local Sources (issue #616).** It reads each built
  Store's `analyses.tsv` once, preserves missing or inapplicable values as
  `NULL`, refuses malformed measurements, and hashes one pinned, single-read
  snapshot of each Store's metadata into the Catalog version, so concurrent
  replacement cannot mix releases, turn an interrupted publication into NULLs,
  or hide changed measurements in a cache.
