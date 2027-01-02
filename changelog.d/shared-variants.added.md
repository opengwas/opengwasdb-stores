- **A study's GRCh37 files that all list the same variants are lifted once
  (`pixi run shared-variants`).** The list is oriented to the GRCh37 reference, its
  indels settled by the population's common variants, lifted, and given the LD panel's
  frequencies; each file's effects are then put on the result. For Sun et al. 2018,
  3,283 files of 10.6 million rows, that is about 25 CPU seconds a file, not 5 minutes.
  The `lift` lineage names the panel, so a release marks such a file `reference_panel`.
- **A cis region policy can keep Analyses with no target span**
  (`region_policy.untargeted_keep_signals`): such an Analysis keeps its signals and the QC
  panel, and has no cis window.
  Rows that reach one GRCh38 variant from two GRCh37 places are both left out.
