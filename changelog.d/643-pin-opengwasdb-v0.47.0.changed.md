- **opengwasdb moves to 0.47.0** (opengwas/opengwasdb#614, #615, #616). A Dense
  or Hybrid build, and a splice, now refuse an Analysis that would be stored with
  no associations, naming it, and `validate` holds a release to the same.
  `rescale-effects` can now correct an Analysis declared standardised that no
  build divided: `linear_0_1` for a binary trait, and `divide_sd` for a trait on
  its own unit, both measured from the Analysis's own SEs, on residual SE planes
  too. The resolver module and the completion code are unchanged from 0.45.0.
