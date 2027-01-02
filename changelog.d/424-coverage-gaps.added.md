- **The Analysis Catalog says where a genome-wide Analysis has almost no observed associations (#424).** The new
  `coverage` and `coverage_gaps` tables list runs of 3 Mb or more that hold under 5% of what is expected, and mark
  Analyses whose coverage is very uneven. `pixi run silhouettes` counts them from each genome-wide Store before
  `pixi run catalog`, and only for Stores that changed.
