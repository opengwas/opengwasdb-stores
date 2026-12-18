- **A same-ID correction can be rehearsed in memory, and every route still refuses one
  (#626, ADR 0045's 17 December amendment).** An increment may declare `corrections`, each with
  an `analysis_id`, an `outcome` (`imputation_corrected` or `study_count_n_excluded`) and a
  reviewed `reason`. `ogstores.correction.rehearse` checks the declaration and folds it through
  the existing pure fold. The fold swaps the Analysis's one active row and its sidecar rows in
  splice order, renumbers `analysis_index` and adds no removal exclusion. A re-admission, a new
  id, a material change and a removal are each refused. `bundle-check`, the amendment check and
  the increment route now refuse any increment that declares a correction. Nothing is written
  and nothing is published.
