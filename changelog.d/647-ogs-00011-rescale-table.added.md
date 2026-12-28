- **OGS-00011's effect-scale correction table is in its bundle**
  (`stores/OGS-00011/corrections/rescale-ogs-00011.tsv`, #643, #647): the 216
  Analyses `opengwasdb rescale-effects` puts on their true scale, the 224 the
  owner approved less the 8 the splice drops (GCST90267408-411,
  GCST90444391-394). 133 go from per SD back to the source's log odds (120) or
  log hazard (13), and 83 from a linear model on 0/1 to log odds. The staged
  release took 9 min 57 s at 32 workers and 1.2 GB; it is published with
  `publish-correction` once the owner approves it.
