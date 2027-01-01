- **The Analysis Catalog carries each Analysis's hit counts, imputed count and Manhattan silhouette (#424).**
  `n_hits_5e8`, `n_hits_5e6`, `n_hits_5e4` and `completion_n_imputed_total` are copied from each built Store's own
  `analyses.tsv`. The new `silhouettes` table holds the strongest association and the number of
  Clump Leads in each 6 Mb of the genome, 518 slices an Analysis. `pixi run silhouettes` reads them from the Stores' Top Hits before `pixi run catalog`, and only for
  Stores that changed since: all 20,487 Analyses of 14 listed Stores took 35 seconds. eQTLGen, which is cis only,
  has none.
