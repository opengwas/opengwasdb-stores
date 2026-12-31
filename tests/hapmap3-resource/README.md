# HapMap3 GRCh38 Reference Resource test suite

Tests for the maintained HapMap3 GRCh38 CPRA list, its derivation and its
verifier (opengwas/opengwasdb-stores#208, #607, epic #214).

## Contracts and invariants covered

1. **Declaration completeness** — `resources/reference-resources/hapmap3-hg38/resource.yaml`
   declares `resource_id`, `kind: variant_list`, `genome_build: GRCh38`, the
   CPRA convention, an external reference-root `location`, `row_count`, the
   source/CPRA checksums, the dbSNP table's and Byte Genome's identities, and
   every count by reason, which balance; `provenance.json` is the derivation's
   report and agrees with it.
2. **Derived byte identity** — the declaration pins the 1,216,321-row list's
   SHA-256; where the reference root is present the in-place list is re-hashed
   and counted, and the test skips (not fails) where it is absent, as in CI.
3. **Normal-CPRA rule** — the verifier applies ogquery's `parse_cpra` and
   requires the line to be its normal spelling: `chr` prefixes, lower-case
   alleles, trimmable pairs, alt contigs and identical alleles are refused, and
   it agrees with the engine's `read_variant_list` for a 0.4.0 Store.
4. **Derivation** — `build_hm3_cpra.derive`, against a fake dbSNP table and Byte
   Genome, names an rsid only by the one CPRA dbSNP gives it (following merges
   and disputes), counts every other by reason, and refuses two rsids that
   would become one CPRA.
5. **Loud refusals** — missing, malformed, duplicate, non-normal,
   wrong-length, wrong-byte-count and checksum-mismatched lists all raise with
   the path (and line number for a bad line); `main` exits `2`. Source MD5/SHA,
   rsID row count, source header, and the rsID reconciliation balance are gated
   the same way.

## Running the suite

```sh
pixi run python3 tests/hapmap3-resource/test_hapmap3_resource.py
# or through the repository orchestrator
pixi run test-python
```

The suite is hermetic: it uses tiny in-memory fixtures and never requires the
reference root. The one in-place test self-skips when `/data/opengwasdb/reference/`
is unavailable.
