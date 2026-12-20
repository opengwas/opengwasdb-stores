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

The command can repair any 0.4.0 Observed-Only Dense or Hybrid release that carries no N.
That says which Stores it *could* be pointed at, not which ones are to be repaired. The
owner's rulings of 12 Dec 2026 on opengwas/opengwasdb-stores#619 set the current routes,
and they replace the original three-Store repair plan. Only OGS-00011 is repaired in place.

| Store | Can the command take it? | Current route |
|---|---|---|
| OGS-00011 (EUR Hybrid) | Yes, as its Observed-Only release. Manifest: `stores/OGS-00011/analyses.tsv` as the build used it, or the one `release-eur-hybrid-full.yaml` regenerates. Opt-outs: `sample_size_column_exclusion_reason` for the fraction sources GCST004772 and GCST006979, and for the fifteen study-count sources GCST011071 to GCST011086 except GCST011079 (`sample-size-column-exclusions.tsv`). | **First, and only if it passes its proof and is approved** (#619). Prove before writing (`--prove-only`); #588's dry run was on a hardlinked copy limited to about 10 flagged Analyses. If the staged correction fails the agreed proof, the smallest safe alternative is documented and approved before it runs. Write into a staged copy only, and validate it again with the released engine. It is re-completed after opengwas/opengwasdb#587. Nothing is published without the owner's approval. Never resume the stale checkpoint of the stopped unweighted completion. |
| OGS-00032 (EAS), OGS-00033 (AFR) Hybrids | No. Both were Reference-Completed in place on 9 Dec 2026, so no 0.4.0 Observed-Only release exists, and the repair refuses a completed one. ADR 0117's survey found no N below 1 in either. | **Rebuilt, not repaired**, after OGS-00011's repair has run (#628). Each Store is rebuilt Observed-Only from its pinned sources with N-aware `build-hybrid` (opengwas/opengwasdb#586), then re-completed after opengwasdb#587. Never patch the completed copies. Never promote the earlier old-rule staged builds (`45ea0397` reused completed release IDs): they are historical comparison evidence only. |

A Reference-Completed release is refused: repair its Observed-Only release, then complete
it again. A release that already carries N is refused too.

## The command

Run it from the pinned environment (`pixi run`), never from a checkout of opengwasdb:
`pixi.lock` names the engine commit, and the repair stamps it. The current route runs it
for OGS-00011 only (above). The placeholder `OGS-000NN` keeps the form general, and a
release the command can take is still not approved for it.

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
