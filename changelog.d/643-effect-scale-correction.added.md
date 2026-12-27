- **A wrong effect scale can be corrected in a published Store, without a rebuild** (#643).
  `pixi run publish-correction` now also publishes a release `opengwasdb rescale-effects` wrote,
  as the third same-ID outcome, `effect_scale_corrected`. The owner accepts it with the reviewed
  table, which the Release Bundle keeps. The registry holds the engine's record to that table, the
  release's rows to its parent's and a sample read back from both, reading no plane, then archives
  the old release, corrects the bundle's scale columns and records the erratum.
