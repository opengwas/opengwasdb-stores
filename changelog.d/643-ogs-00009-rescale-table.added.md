- **OGS-00009's reviewed effect-scale table** (#643):
  `resources/generators/ukb-b/effect-scale-review/rescale-ogs-00009.tsv`. It
  holds 1,846 binary traits as `linear_0_1` and 397 ordered-category and count
  traits as `divide_sd`. Each `divide_sd` row's `source_unit` is the field's unit
  from UK Biobank Showcase, or its codes as PHESANT modelled them (PHESANT
  `bac7955d` reorders or merges 228 of the codings first: facial ageing's
  model saw 1 younger, 2 about your age, 3 older). `unchanged-ogs-00009.tsv`
  gives the 256 continuous and 15 ordered traits left as they are, each with its
  reason. `build_rescale_table` writes them from the committed evidence alone
  and refuses, before writing anything, unless it holds the registered Store's
  2,514 Analyses, each once. `rescale-effects --plan` with opengwasdb 0.47.0
  accepts all 2,243 rows on the live Store.
