- **`publish-correction` reviews the engine's two new effect-rescale lines**
  (opengwas/opengwasdb#616, engine ADR 0122; #643): `linear_0_1` with the
  `implied_sd` its guard read, and `divide_sd` with `implied_sd` and the
  `source_unit` the table states. Those and the bare line are the only shapes
  accepted. `implied_sd` must have a finite positive `sd`, a finite non-negative
  `dispersion` and at least 100 `cells`. A `source_unit` that says SD, z-score,
  rank or normalised is refused. A `divide_sd` Analysis must come out as SD units
  per the SD its own SEs imply (`estimated_from_source_maf`, never
  `source_provided`), with its unit as `original_effect_scale`. Its erratum must
  say "per SD, estimated from the study's SEs", and must not call it the trait's
  own SD. The reviewed table may add a `source_unit` column, and the Validation
  Record keeps each line's `implied_sd` and `source_unit`.
