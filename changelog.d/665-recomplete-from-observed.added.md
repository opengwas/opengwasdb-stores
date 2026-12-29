- **A published Dense or Hybrid release can be completed again without a rebuild
  from source.** `pixi run recomplete <id>` extracts the live Store's observed
  associations (`opengwasdb extract-observed`), proves them against it, runs the
  recipe's completion phase and publishes the result; the live Store serves its
  imputed associations throughout and is archived when replaced. The recipe
  declares the new completion and a `release_revision`. It needs an engine from
  opengwasdb v0.50.0, and refuses a release corrected, extended or rewritten
  since its completion (stores#665; ADR 0037, amendment proposed).
