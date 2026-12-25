# Repairing a Store built without per-variant N

A 0.4.0 Dense or Hybrid Store built before opengwasdb ADR 0117 holds every association
but none of its sources' per-variant N. `opengwasdb repair-sample-sizes` (ADR 0118, epic
opengwas/opengwasdb#579) writes the N into it: it re-reads each source once, matches every
row to its stored cell by key and z, proves it matched, writes the `n` grid into a staged
copy and validates it. By default it then swaps the copy in for the release; `--into`
writes it to another path and swaps nothing. Each repaired release has a fresh
`release_id`, so it is a publication (the orchestrate skill's Store build gates): the
owner approves its command, host, budget and effect before it runs. Merging a change to
this page approves none of it.

## Applies to

The command can take a 0.4.0 Observed-Only Dense or Hybrid release that carries no N; it
refuses a Reference-Completed release and one that already carries N. That is technical
eligibility, not a route. The owner's rulings on opengwas/opengwasdb-stores#619 set the
routes and replace the original three-Store repair plan. No live Store is to be repaired
or swapped in place.

| Store | Technically eligible? | Current route |
|---|---|---|
| OGS-00011 (EUR Hybrid) | Yes, as its Observed-Only release. Its manifest carries `sample_size_column_exclusion_reason` for the fraction sources GCST004772 and GCST006979 and the fifteen study-count sources GCST011071 to GCST011086 except GCST011079 (`sample-size-column-exclusions.tsv`). | The existing staged correction, used only if it passes the agreed proof and the owner accepts it (#619). It is validated again with the released engine and re-completed after opengwas/opengwasdb#587 before any publication. If it fails the proof, any alternative is proposed and approved separately before it runs. The stopped unweighted completion's checkpoint is never resumed. |
| OGS-00032 (EAS), OGS-00033 (AFR) Hybrids | No: both are Reference-Completed. | Rebuilt Observed-Only from pinned sources with N-aware `build-hybrid` (opengwas/opengwasdb#586) after OGS-00011, then re-completed (#628). The completed copies are never patched, and earlier staged builds are never promoted. |

## The command

The example is generic. It shows a hypothetical, separately approved run that writes to
an isolated path with `--into`; it is not the route for any current Store, and it never
swaps a live Store. Run it from the pinned environment (`pixi run`), never from a checkout
of opengwasdb: `pixi.lock` names the engine commit, and the repair stamps it.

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

# 2. Only once separately approved: the same command with --into <isolated path>
#    in place of --prove-only. It writes the repaired copy there and swaps nothing.
```

- `--byte-genome`, `--dbsnp` and `--variant-reference` must be the build's own inputs; the
  repair refuses any whose digest differs from the release's `provenance` record.
- `--n-workers` is the number of Analyses read at once.
- Wrap an approved run in `systemd-run --user --scope -p MemoryMax=<budget>`, so the
  memory cap is part of the approved budget.
- Spill and temporary files go under `/data/opengwasdb/work` (`TMPDIR`), never `/tmp`.
- The manifest must name exactly the release's Analyses. One that misses a fraction
  source's `sample_size_column_exclusion_reason` stops the repair at its first row below 1.
  One that misses a study-count source's stops it at that Analysis, whose largest N is
  under 1% of its `sample_size` (ADR 0117 decision 6).

## Evidence to record

The JSON it prints (per Analysis: scope, rows matched and proved, rounded, excluded), the
log, the `provenance.sample_size` block of the repaired release, and a `contract-check`
pass for the new `release_id`.
