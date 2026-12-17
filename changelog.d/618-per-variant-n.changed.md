- **Per-variant N reaches the stores layer (opengwasdb epic #579, #618).** OGS-00011's
  release config lists GCST004772 and GCST006979 in `sample-size-column-exclusions.tsv`,
  and its manifest generator emits `sample_size_column_exclusion_reason` for them, the
  opt-out the N-aware builders and `repair-sample-sizes` read (ADR 0117). The query
  walkthrough shows `n` and `n_basis` (`stored`, `analysis_level`, `fallback`);
  `docs/sample-size-repair.md` holds the repair command for OGS-00011, OGS-00032 and
  OGS-00033. The engine pin is opengwasdb's integration branch at `6d105a51`, and
  ogquery's, until #579 merges.
