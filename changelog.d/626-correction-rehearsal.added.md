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
  was folded. A correction carries only its declared replacements, with no ordinary add or
  drop. A declaration supersedes an earlier row only through its actual replacement row and the
  same underlying Analysis, checked across sidecars. Eligibility is read from the bytes folded,
  and the folded outcome keeps exactly one active row per id, no exclusion for an active id and
  only reviewed opt-outs of per-variant N. A study-count declaration's reason and its row's
  reason must both be the reviewed one, found by `source_analysis_id` as the generator finds
  it, and never replace a fraction exclusion. The fold splits tables only at physical TSV
  records, so a U+2028 inside a field no longer cuts a retained row in two. A withdrawn
  correction is kept as checked history and no longer blocks a later rehearsal, even one
  correcting the same id. Only its declared, carried ids are spared the collision check, and
  it never replaces or supersedes anything. The contract is
  `docs/spec/increment-correction-rehearsal.md`. `bundle-check`, the amendment check, the increment route and `increment.fold` now
  refuse any increment with a `corrections` key, whatever its value. Nothing is written and
  nothing is published.
