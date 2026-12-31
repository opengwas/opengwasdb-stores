- **The 0.4.0 rebuild's CPRA LD references and completion panels are registered, each with its kind, Byte Genome
  digest, own digest and source Stores (stores#576, opengwasdb#526).**
  - OGL-00001 to OGL-00005 are the five one-Store HGDP+1kGP Genotype Stores (format 0.3.0, ADR 0113), and OGL-00006
    is the Pan-UKB EUR CPRA LD Store converted from its 0.2.0 donor (opengwasdb#532). They are under
    `/data/opengwasdb/ld-stores/<label>-<kind>-0.3.0-<digest8>/`, beside the 0.1.0 Stores, which are unchanged.
  - OGL-00007 is the EUR composite panel (opengwasdb#539), and OGL-00008 to OGL-00011 are the AFR, EAS, SAS and AMR
    panels (opengwasdb#428). Each is `resources/reference-resources/<resource_id>/resource.yaml`, under
    `/data/opengwasdb/reference/<resource_id>/panel/<ANC>`. The EUR panel's UK Biobank regions file is committed beside
    its declaration.
  - A record now carries the engine's own Store digest, `engine_provenance_sha256` (ADR 0106 §4), beside the registry's
    `provenance_sha256`. The engine digest is required of a 0.3.0 Store's record. The two differ wherever the
    provenance holds a non-ASCII character as text, which every Genotype Store's does.
  - A converted import's record keeps its donor (`converted_from`), its donor-rows-only ruling and its frequency
    basis. Its per-chromosome conversion ledger stays in the Store.
  - A CPRA-native panel declares a `cpra_panel` section: its `ld-panel-digest`, its Byte Genome digest, and its
    sources by OGL id and engine digest. The index refuses a panel whose source is no record of that digest, kind,
    panel id or ancestry, or of another genome.
  - The 0.4.0 recipes do not pin these yet: that waits for stores#572.
