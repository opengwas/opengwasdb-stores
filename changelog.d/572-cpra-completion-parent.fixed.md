- **The Runtime Guard checks 0.4.0 completion parents before Store writes
  (#572).** A scheduled 0.4.0 Completion Step requires a reused 0.4.0 parent
  for both same-ID and separate-parent releases. For same-ID completion, a
  preceding Build Step can supply the required parent in the same run.
