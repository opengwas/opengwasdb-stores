- **`manifest_generation.providers.besd.interval_values` writes the INTERVAL blood RNA study's
  cis-eQTLs and cis-sQTLs as BESD file sets from the study's own tables.** 118,387,323 and
  344,051,600 associations, in 19 and 57 seconds on 8 processes. SMR's copy had SEs up to 3.7%
  too large, and had lost one gene and the associations of six variants whose positions are
  round numbers. `indel_directions` checks which allele of each indel is GRCh38's, from known
  variants and the study's rsids: it turns about 1 in 1,800 round.
