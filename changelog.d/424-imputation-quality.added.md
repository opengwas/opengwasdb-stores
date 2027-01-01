- **The Analysis Catalog summarises how well each Analysis's imputed associations are predicted (#424).**
  The new `imputation_quality` table gives the mean and percentiles of `r2_pred` in nine bands of the
  reference panel's minor allele frequency. `pixi run silhouettes` reads them from each Reference-Completed
  Store before `pixi run catalog`, and only for Stores that changed.
