- **OGS-00011's generator carries the owner's sample-size rulings of 24 Dec 2026
  (opengwasdb#579, #618).** A new reviewed table, `sample-size-overrides.tsv`
  (`release_policy.sample_size_overrides`, columns `analysis_id`, `sample_size`, `reason`),
  replaces an Analysis's `sample_size` in the resolver manifest and `analyses.tsv`, and
  its reasons are carried in the resolution receipt's contract. It sets GCST90281162,
  GCST90281170 and GCST90281177 (Hamilton et al., UK Biobank HES) to their source's
  constant `n`, 555, 2,628 and 1,314, in place of the metadata's 431,365; `n_cases` and
  `n_controls` stay as given. An override for an Analysis outside the release, a value
  that is not a positive whole number, or an Analysis that is also in
  `sample_size_column_exclusions` is refused. GCST90854190, whose `n` is 1 on every
  row, joins the column exclusions and keeps its metadata `sample_size` of 429. A receipt
  written before this change is stale: re-run `resolve` (every record is reused except the
  three whose `sample_size` changed).
