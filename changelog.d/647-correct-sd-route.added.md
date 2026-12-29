- **`publish-correction` reads the engine's `correct_sd` (opengwasdb ADR 0122 decisions
  21–27, #647).** The accepted table may add `stored_n_evidence` and, after it, `n`, as the
  engine reads them; the engine's fourth line shape is read and held to it: the SD at each
  cell's own stored N with the N it used and its 10% frequency floor, the same cells at the
  recorded `sample_size`, every frequency's cells, the evidence and the typed `n`, each of
  which must be the accepted table's. A `correct_sd` line's columns must be a build's at
  each variant's own N: only `original_sd` and its dispersion move, by the measured SD, and
  the factor is exactly the old SD over the new. The engine is opengwasdb 0.52.2, pinned by
  #699 and confirmed by the owner for this correction; OGS-00011's correction of 114
  Analyses was rehearsed to publication on private copies at 0.50.0 and 0.52.2, with the
  same factors, SE cells and records.
  A `correct_sd` line measured from the completion panel's frequencies (opengwasdb ADR 0122
  decision 28) is read too: its `frequency_panel` must be the panel the release records and
  named by its evidence, and its `implied_sd_by_frequency` four bands that together hold
  `implied_sd`'s cells, each within the recorded limit; its SD stays
  `estimated_from_reference_maf`.
