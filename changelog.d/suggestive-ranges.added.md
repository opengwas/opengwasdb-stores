- **A region policy can keep the flanks of weaker signals.** `region_policy` takes
  `suggestive_flank_bp` and `suggestive_min_maf`, together: every row within the flank of a
  suggestive row at or above the minor allele frequency floor is kept, so credible sets can be
  computed for it later. Rarer suggestive rows still keep only their leads. The ranges are recorded as
  `suggestive_trans` regions, which completion does not impute. A policy that declares neither
  filters, and is recorded, as before.
