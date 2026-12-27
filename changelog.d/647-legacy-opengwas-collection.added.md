- **The legacy OpenGWAS studies are a Source Collection, `opengwas-ieu-ab`, that
  can add to OGS-00011's shared EUR Hybrid (#647, ADR 0046).** `pixi run
  opengwas-legacy` takes a dated, checksummed snapshot of the data session's lists,
  writes the Source Metadata Table from the legacy metadata (missing values listed,
  never defaulted) and an Acquisition Manifest that follows each of the 390 files
  back to its VCF checksum by checksum, through lift, X merge, panel frequencies and
  repair, in about 30 s; places the data session's reviewed rows beside the
  collection's own release config after checking their columns and checksums; and
  names every study the registry would hold, by what it lacks. The config shares
  OGS-00011's policy digest; OGS-00011 itself is not yet declared shared.
