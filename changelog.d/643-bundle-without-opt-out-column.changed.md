- **A correction's bundle agreement accepts a bundle without
  `sample_size_column_exclusion_reason`** (#643) only where neither the
  release nor the acceptance records an opt-out of per-variant N, as for
  OGS-00009, whose published bundle predates the column. The review notes it;
  nothing is added to the bundle, and any other absent column is still refused.
