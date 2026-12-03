# Fixtures for the clumps pipeline smoke test

- `test-panel/` is the engine's **Test Panel** (a real slice of HGDP+1kGP v2 EUR: 1,061
  variants on chr21 and chr22, 771 samples; its own README has the source and terms),
  copied unchanged from `opengwasdb`'s `tests/ld/data/test-panel/` at commit `c8ebe4ca`
  (`panel.pgen`, `panel.pvar`, `panel.psam`, `panel.keep`, `pcs.eigenvec`). To refresh: copy
  those five files from the engine at the pinned commit.
- `rows.tsv` is its 911 SNV rows with the panel's simulated GWAS z (`gwas/z.tsv`, same
  commit), as `chrom pos ref alt z`. Regenerate by joining `panel.pvar` (SNV rows) to
  `gwas/z.tsv` by row order and dropping rows with no z.

No single-chromosome panel is committed: the Test Panel is one pgen over both chromosomes and
splitting it needs `plink2`, which this repository's environments do not carry.

- `test-panel-ld-store/` is the engine's committed **Test Store**: the Test Panel's EUR LD Store
  (LD Store format 0.2.0, sorted-form keys), copied unchanged from `opengwasdb`'s
  `tests/ld/data/test-panel/store/` at its v0.33.0 merge (`2ae3490e`). The test copies it per run.
  The test used to build this Store with `opengwasdb ld build`, but since opengwasdb#525 that command
  writes CPRA-form Stores only (it requires `--byte-genome`), and the engine refuses to join a 0.3
  release, which is what this repository still builds (`ogstores.runtime.REQUIRED_FORMAT_VERSION`),
  to one (ADR 0108 §9). To refresh: copy the directory from the engine at the pinned commit.
