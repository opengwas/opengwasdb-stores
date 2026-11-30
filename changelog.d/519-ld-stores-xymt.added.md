- **The HGDP+1kGP recipe plans three Genotype Stores per panel** (opengwas/opengwasdb#519,
  ADR 0109): `pixi run ld-stores build --store main|Y|MT` builds chromosomes 1 to 22 and X,
  Y alone, or MT alone, each with its own record. A Y or MT input whose keep is not the one
  its conversion record names, and an X psam without every kept sample's sex, are refused
  before anything runs. Records gain `chromosomes` and `provenance.ploidy` (the conversion
  hashes). Nothing is built or published by this change.
