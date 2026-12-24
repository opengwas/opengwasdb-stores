- **OGS-00011's generator carries the owner's case-count and placeholder rulings of 24 Dec 2026
  (opengwasdb#579, #618).** A new reviewed table, `case-count-overrides.tsv`
  (`release_policy.case_count_overrides`, columns `analysis_id`, `n_cases`, `reason`), replaces an
  Analysis's `n_cases` in `analyses.tsv` and derives its `sample_size` as `n_cases + n_controls`
  (also in the resolver manifest); its reasons are carried in the resolution receipt's contract.
  It sets GCST90281162, GCST90281170 and GCST90281177 (Hamilton et al., UK Biobank HES), whose
  source's constant `n` column is the case count, to 555, 2,628 and 1,314 cases (sample sizes
  431,335, 431,235 and 431,299; `n_controls` stay as recorded), and the three join the column
  exclusions, since that `n` is not a per-variant sample size. A case-count override for an
  Analysis outside the release, a value that is not a positive whole number, an Analysis that is not
  case-control or has no whole-number `n_controls`, or one not also in
  `sample_size_column_exclusions` is refused. GCST90854190, whose `n` is 1 on every row, joins the
  column exclusions and keeps its metadata `sample_size` of 429. A receipt written before this
  change is stale: re-run `resolve` (every record is reused except the three whose
  `sample_size` changed).
  The reviewed policy tables (`p_value_tests`, `maf_threshold_overrides`, `sample_size_column_exclusions`,
  `case_count_overrides`) name an Analysis by its registry (Store) `analysis_id`, which a connector may
  declare apart from the source's; the generator resolves each to the source id before resolution, so a
  row never lands on a different Analysis. `n_controls` is read exactly, so `4000.0` counts as 4000 and
  its recorded spelling is kept.
