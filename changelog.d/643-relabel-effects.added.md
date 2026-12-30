- **An effect-scale correction can say what its effects are (#643, ADR 0047).** `publish-correction`
  accepts the engine's `labels_only` basis, the five effect label columns on any line that sets one,
  `source_units` with its unit, and case counts that are `unknown` on a log scale. The labels stay in
  the Store and its Validation Record; a rebuild is refused until the bundle carries them, so none is
  lost. A correction to `source_units` can be published only once the pinned engine knows that scale.
