- **The HGDP+1kGP recipe builds one Genotype Store per ancestry** (opengwas/opengwasdb#538,
  opengwas/opengwasdb-stores#575; opengwasdb ADR 0113): `ld-stores build --kind genotype_store --panel <P>`
  plans one engine build of chromosomes 1 to 22, X with its PARs, Y and MT, each Y and MT fileset staged with its
  conversion record and Effective Keep (the mask the engine reads), X with its drop record. `--store main|Y|MT`,
  which built three Stores per panel, is now refused with a message saying the Store is one; the borrowed PC Check and
  the build order go with it. `--chromosomes` builds a smaller proof Store. Records of format 0.3.0 gain
  `provenance.chromosome_n` (each chromosome's n) and require the Byte Genome's digest; older three-Store records read
  as before. LD Store builds are unchanged. Nothing is built or published by this change.
