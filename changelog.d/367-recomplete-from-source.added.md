- **A published Dense or Hybrid release can be rebuilt from source without
  withdrawing its imputed associations.** `pixi run recomplete <id>
  --from-source` runs the recipe's build phase and then its completion in a
  private folder, and publishes only the finished Store; the live one serves
  until then and is archived. `--hold` stops before publishing, so the new
  Store can be compared first (opengwas/opengwasdb#367; ADR 0037, amended). A release changed by an
  Increment or an effect-scale correction can be rebuilt this way when its rows
  apply every correction, and its record keeps them.
