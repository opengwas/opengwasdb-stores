- **Declared effect scales can be tested against the sources' own standard errors** (#643).
  `pixi run effect-scale-screen` compares each Analysis's implied SD with the one log odds, a linear
  model on 0/1 or a standardised trait would give, and passes, converts, holds or marks it untested. It
  also holds a source whose SE ignores allele frequency, as effects per standard deviation of genotype
  do, and one whose SE is rounded so coarsely that beta/SE is imprecise. A reviewed decisions table settles the held ones. It writes one table: it changes no Store or bundle.
