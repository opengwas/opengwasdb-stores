- **Reconcile the Increment publication route (#560).** A Drop whose Add rows are all excluded
  now plans and publishes from its splice alone. Publication compares every Step Record's argv
  exactly with the plan (a `.partial` alias of a canonical input is refused), requires the
  Observed-View verdict to pass, and binds every Step Record digest in the Stage, prepare and
  recovery receipts. The atomic fold regenerates `summary.yaml`. ADR 0045 §6 now states the
  active-format semantics, the native CPRA pins and the private lease against the ordinary
  release lock.
