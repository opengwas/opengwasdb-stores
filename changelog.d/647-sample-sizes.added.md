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
  `sample_size_overrides`, `sample_size_column_exclusions` or
  `sample_size_confirmations` row (both right, for those bytes) settles it, and a
  screen made before the check holds it as out of date. The screen finds the `n`
  column by the engine's header rules and takes the typical `n` over every row.
  Only rows a Store holds are exempt from the scale and `n` gates, never its
  excluded audit rows. A changed total, column opt-out, confirmation or `n` flag
  makes a saved render stale: every row-decision table is declared once. A count
  that cannot stand is that study's refusal, not the run's. The legacy route
  places all three tables, and `lacks` lists the four studies whose cases and
  controls do not add to their total.
