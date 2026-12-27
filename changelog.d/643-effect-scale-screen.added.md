- **Declared effect scales can be tested against the sources' own standard errors** (#643).
  `pixi run effect-scale-screen` compares each Analysis's implied SD with the one log odds, a linear
  model on 0/1 or a standardised trait would give, and passes, converts, holds or marks it untested. It
  also holds a source whose SE ignores allele frequency, as effects per standard deviation of genotype
  do, and one whose SE is rounded so coarsely that beta/SE is imprecise. A reviewed decisions table settles the held ones. It writes one table: it changes no Store or bundle.
- **A new Analysis is resolved only on a scale verdict for its file** (ADR 0046 §9). The screen now writes
  each file's `checksum`, hashed in the same read at no extra cost (18.6 s against 22.4 s on a 583 MB file).
  A release that names `release_policy.effect_scale_screen` or `effect_scale_decisions`, a shared Hybrid and
  every Increment refuse a row with no screen `pass` for that checksum and declared scale and no reviewed
  decision. The screen's `measured_status` is read, which `--decisions` never rewrites, so a decision
  the screen was given counts only if it is still in the release's table. A row still on the file and
  scale a built release or a published Increment holds is unaffected; a Candidate Bundle or an open
  Increment exempts nothing. On OGS-00011's full
  config, the filled GCST90000512, screened `hold` as log odds and declared `sd`, is refused.
