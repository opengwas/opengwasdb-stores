- **Manifest Generation builds an Analysis on its reviewed effect scale** (#643, ADR 0046 §9).
  `release_policy.effect_scale_decisions` gives each corrected Analysis its scale, the source
  repair its file needs, its case and control counts, and the source and reason. A listed
  Analysis is built through the method tier that stores its scale, so a rebuild from source gives
  what `opengwasdb rescale-effects` gave the published Store. A decided repair that the
  Analysis's Acquisition Manifest row lacks refuses its resolution, and so does a repair no
  decision names. `effect-scale-screen --decisions` reads the same file. OGS-00011's table (243
  Analyses) is derived from the owner's review by `derive_effect_scale_decisions`.
- **A record whose Top Hits disagree is held unless reviewed** (opengwasdb ADR 0124). It is
  excluded as `hits_disagree_unreviewed`, with its counts, unless `release_policy.hits_decisions`
  lists it. OGS-00011's table lists 38 kept Analyses.
- **A panel-filled source is resolved as the panel's** (opengwasdb ADR 0123). The resolve
  manifest carries `eaf_source` and the publication's ancestry. The Analysis is
  `source_trusted_no_af` and `estimated_from_reference_maf`, with a 1% observed floor. A panel
  source with no publication ancestry is refused.
- **A forced rebuild of a rescaled release goes ahead once its bundle applies the correction.**
  Each rescaled row must carry the corrected scale columns. A `linear_0_1` row must also read
  the repaired copy that the bundle's new `sidecars/source_repairs.tsv` names. GCST90029005 is
  refused when built from its original file (x4.279). `bundle-check` holds that record to
  `analyses.tsv`. An Increment's replacement from a repaired copy carries its row, and the fold
  adds it, creating the file if the bundle has none, so a repair published as an Increment leaves
  the bundle rebuildable.
- The Analysis Catalog carries each Analysis's `eaf_source` (`study`, or `reference_panel` when
  some or all of its frequencies are the LD panel's) and `se_from_p_value` (the fraction of its
  scanned rows whose SE was derived from P), read from its Store's `analyses.tsv` with the other
  built measurements, NULL for a Store built before them (#643).
- **A repaired copy is held to the counts it was made with.** The Acquisition Manifest's new
  `repair_parameters` and `source_repairs.tsv`'s `parameters` carry a `linear_0_1` or
  `neff_z_to_log_or` copy's case fraction (and expected effective N), bound to its checksum.
  Generation refuses a copy whose parameters are not those the reviewed counts give, and so does
  the forced-rebuild gate against the row's counts.
- **A repaired copy of a panel-filled file keeps the panel marker**, found by following the repair's
  lineage to the record beside the original. A file completed with `--fill-gaps` keeps the ordinary
  MAF floor; only one with no frequencies of its own takes 1% (owner's decision, 27 December 2026).
