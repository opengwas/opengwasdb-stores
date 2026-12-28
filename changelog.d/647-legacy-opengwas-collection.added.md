- **The legacy OpenGWAS studies are a Source Collection, `opengwas-ieu-ab`, that
  adds to OGS-00011's shared EUR Hybrid (#647, ADR 0046).** `pixi run
  opengwas-legacy refresh` copies the data session's lists into a copy named by
  its content, writes the Source Metadata Table from the legacy metadata (missing
  values listed, never defaulted) and an Acquisition Manifest whose lineage hashes
  every file once (lifted copies and VCFs too) against a cache kept by path, size
  and modification time, and freezes the inventory: all staged, and swapped in
  whole. `place-reviewed` places the data session's reviewed rows after checking
  their columns and checksums; `lacks` names every study the registry would hold,
  and why. OGS-00011 is declared a shared Hybrid, and the GWAS Catalog's terms are
  recorded `permitted`, both on the owner's rulings of 27 December 2026.
