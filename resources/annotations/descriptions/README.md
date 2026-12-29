# Description Tables

What a published Analysis should say of itself and its Store does not yet. The Analysis Catalog reads both
tables (`analysis_catalog.descriptions`), so a description can be put right without a Store build; the next correction
of the Store should carry it, and its row here can then go.

- `labels.tsv` (#698): 161 legacy studies (`ieu-a`, `ieu-b`) whose label left out the sex, an adjustment or who
  was studied. The owner approved clearer labels on 29 December 2026. Each was read one by one against the
  legacy OpenGWAS fields. The sex is left out where the trait implies it (ovarian cancer), and so are notes
  about methods.
- `ancestry.tsv` (#696): 338 studies of OGS-00011 that the GWAS Catalog's own metadata does not record as
  European only. `assigned_ancestry_share` is the share of all participants recorded as European alone. People
  whose ancestry was not reported count in the total, so it is the least the share can be. It is blank for
  five studies: two are recorded only as "Other" or "Other admixed ancestry", and three pool Europeans with
  another group in one count.

Not covered: legacy studies have no such metadata, so none is in `ancestry.tsv`, and a study missing from it is
not known to be of one ancestry.

A row that no longer fits its Analysis refuses the Catalog build (`docs/spec/analysis-catalog.md`), and a test
checks every row against the committed bundles.
