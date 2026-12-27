- **OGS-00009's reviewed effect-scale table** (#643):
  `resources/generators/ukb-b/effect-scale-review/rescale-ogs-00009.tsv`. It
  holds 1,846 binary traits as `linear_0_1` and 397 ordered-category and count
  traits as `divide_sd`. Each `divide_sd` row's `source_unit` is the field's unit
  or coding from UK Biobank Showcase. `unchanged-ogs-00009.tsv` gives the 256
  continuous and 15 ordered traits left as they are, each with its reason. The
  generator and the Showcase extract are beside them. `rescale-effects --plan`
  with opengwasdb 0.47.0 accepts all 2,243 rows on the live Store in 20 s.
