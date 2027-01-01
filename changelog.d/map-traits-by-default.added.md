- **New Stores get ontology terms looked for by default: `pixi run -e curation
  map-traits --config <release config>` (#161, ADR 0021).** Run after the freeze,
  it looks for an EFO term for every phenotype label whose source gives none,
  adds the confident ones to the Canonical Trait Mapping Table, and lists the
  rest in `assessed.tsv` with a review queue. `generate-candidate` now refuses,
  before it resolves anything, a phenotype label nobody has assessed. Source
  terms still win, molecular Analyses and those already published are exempt, and generation still calls no
  model. On 1,185 labels with known terms it accepted 40%, and 87–89% of those
  were the known term. Its first run mapped 109 of the 177 unmapped legacy
  OpenGWAS labels; no published Store changes. Trait vectors are now computed in
  process, so curation needs no embedding server.
