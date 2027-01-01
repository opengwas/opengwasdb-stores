- **The Analysis Catalog says what was checked and corrected in each Analysis (#424).** New columns hold the built
  Store's checks (`eaf_orientation`, `effect_consistency` and its reason), the fit of Reference Completion
  (`completion_median_pearson_r`), the codes of its source repair and published effect-scale corrections
  (`corrections`), and whether its positions were converted from GRCh37 (`lifted_from`). A new table, `exclusions`,
  counts the Analyses each Store left out, by reason. No Store or bundle changes.
