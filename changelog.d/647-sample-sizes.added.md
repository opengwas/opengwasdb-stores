- **A recorded sample size that is wrong can be corrected, and a file whose `n`
  disagrees with it is held (#647).** The new reviewed table
  `release_policy.sample_size_overrides` (`analysis_id`, `sample_size`, `source`,
  `reason`) replaces the metadata's total for a new Analysis in the resolver
  manifest and `analyses.tsv`, which the engine's phenotype SD reads. A
  case-control Analysis's counts must add to it, and a value that repeats the
  recorded total, or that disagrees with `case_count_overrides`, is refused.
  `effect-scale-screen` now compares each file's `n` with the recorded total in
  the same read and writes `n_max`, `n_typical`, `implied_sd_file_n`, `n_status`,
  `n_reason` and `n_fits`: the N whose implied SD fits the declared scale
  (`file`, `recorded` or `unclear`). Generation holds a new Analysis it flags until a
  `sample_size_overrides` or `sample_size_column_exclusions` row settles it. The
  legacy route places both tables, and `lacks` lists the four studies whose cases
  and controls do not add to their total.
