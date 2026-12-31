- **The Runtime Guard checks 0.4.0 completion parents before Store writes
  (#572).** A scheduled 0.4.0 Completion Step requires a 0.4.0 Observed-Only
  parent in either lineage. A preceding Build Step can supply the parent.
  First publication can resume from a checked Observed-Only staged Store.
  A distinct parent must remain Observed-Only while the child completes.
