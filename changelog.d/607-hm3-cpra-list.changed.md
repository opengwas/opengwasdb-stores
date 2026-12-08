- **The default `hm3` Indexed Variant Subset reads a CPRA HapMap3 list, so a
  0.4.0 Dense or Hybrid Store Release can build it (issue #607).** A 0.4.0 Store
  reads its variant list as normalised `chrom:pos:REF:ALT` CPRAs, and the
  `hapmap3-hg38` declaration named the 0.3.0 ALID list. It now names
  `/data/opengwasdb/reference/hapmap3-hg38/hm3.grch38.cpra.txt` (1,216,321
  CPRAs, SHA-256 `16fea626…`), and `default_hm3_declaration` emits it.
  - **Derivation.** The new `tools/reference-resources/hapmap3-hg38/build_hm3_cpra.py`
    maps the 1,217,311 LDSC rsids through the dbSNP 157 table (`cpra-rsids-v4b`)
    and the GRCh38 Byte Genome. It drops 98 rsids absent from dbSNP, 23 placed
    only off the primary contigs, 0 with several allele-compatible CPRAs, and
    869 allele disagreements (867 of them strand flips, never complemented).
    Named plus dropped equals the source, and the declaration records each
    count and the inputs' identities.
  - **Checksum key.** The resource's `checksums.alid_sha256`/`alid_bytes` are
    now `cpra_sha256`/`cpra_bytes`, which `ogstores.resources`, the
    indexed-subset audit and the generator read. `verify_hm3_resource.py`
    checks normal CPRAs with ogquery's `parse_cpra`.
  - **Checked on a Store.** On a reflinked copy of OGS-00015 (0.4.0 Dense),
    `opengwasdb build-indexed-subset` v0.36.0 resolved 1,130,626 of the
    1,216,321 requested CPRAs and counted 85,695 absent.
