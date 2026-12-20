# Repairing a Store built without per-variant N

A 0.4.0 Dense or Hybrid Store built before opengwasdb ADR 0117 holds every association
but none of its sources' per-variant N. `opengwasdb repair-sample-sizes` (ADR 0118, epic
opengwas/opengwasdb#579) writes the N into it: it re-reads each source once, matches every
row to its stored cell by key and z, proves it matched, writes the `n` grid into a staged
copy beside the release, validates the copy and swaps it in whole. Each repaired release
has a fresh `release_id`, so it is a publication (the orchestrate skill's Store build
gates): the owner approves its command, host, budget and effect before it runs. Merging a
change to this page approves none of it.

## Applies to

| Store | Layout | Manifest | Opt-outs |
|---|---|---|---|
| OGS-00011 | Hybrid | `stores/OGS-00011/analyses.tsv` as the build used it, or the one `release-eur-hybrid-full.yaml` regenerates | `sample_size_column_exclusion_reason` for GCST004772 and GCST006979, the fraction sources, and for the fifteen study-count sources GCST011071 to GCST011086 except GCST011079 (`sample-size-column-exclusions.tsv`) |
| OGS-00032, OGS-00033 | Hybrid | each Store's `analyses.tsv` | none yet; ADR 0117's survey found no N below 1 in either |

A Reference-Completed release is refused: repair the Observed-Only release, then complete
it again. A release that already carries N is refused too.

## The command

Run it from the pinned environment (`pixi run`), never from a checkout of opengwasdb:
`pixi.lock` names the engine commit, and the repair stamps it.

```bash
# 1. Prove, write nothing. Reads, matches, proves and judges every Analysis.
pixi run opengwasdb repair-sample-sizes \
  <artifact-root>/OGS-000NN/store.opengwasdb \
  <build manifest: the analyses.tsv the release was built from> \
  --byte-genome /data/opengwasdb/reference/grch38/GRCh38.primary.bytes \
  --dbsnp /data/opengwasdb/reference/dbsnp/157/derived/cpra-rsids-v4b \
  --variant-reference <the Variant Reference the build took> \
  --source-reader-capability opengwasdb.gwas-ssf --source-assembly hg38 \
  --n-workers 32 --prove-only \
  > <evidence>/OGS-000NN-prove.json 2> <evidence>/OGS-000NN-prove.log

# 2. The repair: the same command without --prove-only, or with --into <new path> to
#    publish the copy elsewhere and swap nothing.
```

- `--byte-genome`, `--dbsnp` and `--variant-reference` must be the build's own inputs; the
  repair refuses any whose digest differs from the release's `provenance` record.
- `--n-workers` is the Analyses read at once; OGS-00011's run used 32.
- Wrap a real run in `systemd-run --user --scope -p MemoryMax=<budget>`, as
  OGS-00011's did (400G), so the cap is part of the approved budget.
- Spill and temporary files go under `/data/opengwasdb/work` (`TMPDIR`), never `/tmp`.
- The manifest must name exactly the release's Analyses. A manifest regenerated from
  `release-eur-hybrid-full.yaml` carries `sample_size_column_exclusion_reason` for the two
  fraction sources and the fifteen study-count sources. One that misses a fraction source
  stops the repair at its first row below 1. One that misses a study-count source stops it
  at that Analysis, whose largest N is under 1% of its `sample_size` (ADR 0117 decision 6,
  amended 14 Dec 2026).

## Evidence to record

The JSON it prints (per Analysis: scope, rows matched and proved, rounded, excluded), the
log, the `provenance.sample_size` block of the repaired release, and a `contract-check`
pass for the new `release_id`.
