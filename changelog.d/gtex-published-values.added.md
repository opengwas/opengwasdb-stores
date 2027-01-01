- **`manifest_generation.providers.besd.gtex_values` puts GTEx v10's own standard errors and
  positions into a BESD file set.** SMR had worked the SEs out from P values, so strong
  associations had SEs that were too large, and it had misread round positions. Over the 50
  eQTL tissues (9,344,466,996 associations) 287,139,732 SEs were more than 1% out, 548
  positions were wrong and 8,687 associations were missing. It also writes the indel table
  `build-ragged-besd --indel-references` reads. `pyarrow` is a new dependency.
