- **opengwasdb v0.47.0's producer receipt and resolver review are the owner's**
  (#643, confirmed on 27 December 2026 at
  https://github.com/opengwas/opengwasdb-stores/issues/643#issuecomment-8128429638),
  resting on byte-identical code with nothing read again under 0.47.0. Every
  review in `reviewed-producers.json` and `reviewed-resolvers.json` is now
  marked `confirmed` (`by`, `at`, `where`), and both loaders refuse a receipt
  holding a review without it, so a draft never takes effect. The new resolver
  review is appended and names only 0.14.1 and 0.47.0; the mark is not part
  of a review's recorded `sha256`, so OGS-00011's staged Increment keeps its
  `f8d88a92` review.
