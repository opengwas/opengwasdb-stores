An Increment source record names the version-2 derived dbSNP table (`format_version: 2`, opengwasdb#541) and refuses a record that names version 1, which the engine no longer reads. Runtime docs list the `admission/18` reasons, Hybrid checkpoint formats 11 and 12, `validate-reference` and `convert-variant-reference`.

The `variant-reference` pre-stage of a CPRA build now passes the build's `--byte-genome` and `--dbsnp` (and lists both as inputs); a recipe whose `variant_reference.options` names either differently is refused (#593).
