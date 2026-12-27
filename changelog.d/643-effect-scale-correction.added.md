- **A wrong effect scale can be corrected in a published Store, without a rebuild** (#643).
  `pixi run publish-correction` now also publishes a release `opengwasdb rescale-effects` wrote,
  as the third same-ID outcome, `effect_scale_corrected`. The owner accepts it with the reviewed
  table, which the Release Bundle keeps, the read-back regions and the list of unsettled Analyses.
  Reading no plane, the registry checks that both releases are Reference-Completed. It checks
  that their file inventories differ only where the command writes, that the engine's record
  matches that table, and that the release's rows match its parent's. A read-back from both
  releases covers each stored copy of the SE. It then archives the old release, writes the
  bundle's corrected scale columns once the new Store is in place, and records the erratum.
  A forced rebuild of a rescaled release is refused until the generator applies the table.
