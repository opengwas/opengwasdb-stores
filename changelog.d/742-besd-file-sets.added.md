- **One Store can be built from several BESD file sets, such as one per tissue (#742).** A release
  config names them in `build.besd_file_sets`, and the Release Bundle lists them in
  `source_snapshot.besd_file_sets`. `manifest_generation.providers.besd.file_sets` writes the
  connectors. The build needs opengwasdb 0.60.0 or later, for `build-ragged-besd --file-sets`.
- The provenance of a frozen inventory names the lineage of a BESD file set once, and not once for each
  of its Analyses.
