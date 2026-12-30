- **`publish-correction` reads the engine's `undo_estimate` and corrected sample sizes
  (opengwasdb ADR 0122 decisions 29–34, #643).** An accepted table may now undo an SD a build
  estimated for a study already per SD, correct a recorded `sample_size` with its evidence
  (alone, as `sample_size_only`, or beside a rescale), and rescale a study again by naming
  the line it follows. The registry holds each line to the table, to the engine's shape and to
  the lines before it, and writes the corrected sample size to the bundle's row. A table's
  optional columns may come in any order, each once. The reviewed table of 367 OGS-00011
  studies and its Release Erratum are in `stores/OGS-00011/corrections/`; publishing them
  needs the owner's separate approval.
