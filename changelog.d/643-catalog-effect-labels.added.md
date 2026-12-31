- **The Analysis Catalog says what each effect means (#643, ADR 0047).** `analyses` carries
  `effect_unit`, `effect_type`, `effect_exposure`, `effect_exposure_unit` and
  `effect_derivation` from each Store's own `analyses.tsv` (opengwasdb ADR 0128). NULL is not
  known. Every published Store reads NULL until its Analyses are labelled. The API returns every
  catalogue column, so it serves them unchanged.
