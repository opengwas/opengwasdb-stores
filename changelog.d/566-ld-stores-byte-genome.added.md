- **LD Store builds and Pan-UKB imports can name an explicit Byte Genome**
  (#566, opengwas/opengwasdb#519). CPRA import records keep the genome
  data path, sidecar hash and sequence digest. Replay preserves the read-only
  donor and brings along the sidecar for a staged Byte Genome. Legacy FASTA
  imports and builds against the existing Stores lock remain available.
  CPRA replay checks the relocated chain against its exact staged path and
  digest, and joined imports preserve the engine's chromosome membership
  and protect the donor from registry writes. Replay matches validated join
  qualifiers by chromosome set even when the engine emits a different order.
