- **A same-ID correction can be rehearsed in memory, and every route still refuses one
  (#626, ADR 0045's 17 December amendment).** An increment may declare `corrections`, each
  exactly `{analysis_id, outcome, reason}`, with `outcome` `imputation_corrected` or
  `study_count_n_excluded`. `ogstores.correction.rehearse` checks the declaration and its history,
  the replacement rows and their sidecars by id. A study-count reason must equal the reviewed
  sample-size-column exclusion the generator reads. It then folds the correction in memory
  through the existing fold. The fold swaps the Analysis's one active row and its sidecar rows
  in splice order, renumbers `analysis_index` and adds no removal exclusion. The rehearsal
  refuses a re-admission, a new id, a removal and a material change. It also refuses a changed
  headline sample size, a duplicate or foreign sidecar row, and a predecessor changed after it
  was folded. `bundle-check`, the amendment check, the increment route and `increment.fold` now
  refuse any increment with a `corrections` key, whatever its value. Nothing is written and
  nothing is published.
