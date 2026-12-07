- **The opengwasdb pin moves to v0.34.1, so a Genotype Store's X keeps a
  byte-identical duplicate record once (opengwas/opengwasdb#553,
  opengwas/opengwasdb-stores#575).** The HGDP+1kGP phased v2 X source holds 4
  variants twice as identical record pairs; under v0.34.0 the AFR one-Store
  build refused them as two records with one CPRA. X conversion now keeps an
  identical duplicate once and drops every copy of one whose copies differ, and
  writes both lists to `chrX.x-duplicates.json` beside the converted fileset.
  The AFR source keeps all 4 once and drops none.
