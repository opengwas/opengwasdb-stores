# hapmap3-hg38

The maintained HapMap3 GRCh38 variant list: the build input of the default `hm3`
Indexed Variant Subset of every Dense and Hybrid 0.4.0 Store Release (epic
[#214](https://github.com/opengwas/opengwasdb-stores/issues/214), tickets
[#208](https://github.com/opengwas/opengwasdb-stores/issues/208) and
[#607](https://github.com/opengwas/opengwasdb-stores/issues/607)).

It is a `kind: variant_list` Reference Resource: the large data lives outside
Git under the reference root (ADR 0015), and `resource.yaml` records what it is,
where it came from, how many rows it has, the checksums of the exact bytes, and
the count of every source rsid not carried across, by reason.

```text
/data/opengwasdb/reference/hapmap3-hg38/
  hm3.grch38.cpra.txt          1,216,321 CPRAs; SHA-256 16fea626…
  hm3.grch38.cpra.counts.json  the derivation's report (= provenance.json here)
  w_hm3.snplist.gz             unmodified LDSC source snapshot; MD5 153ecc2b…
  hm3.grch38.alid.txt          the 0.3.0 ALID list; named by no declaration
```

## The list

One CPRA per line, `chrom:pos:REF:ALT` as ogquery's `parse_cpra` requires it
(the 25 primary contigs, no `chr` prefix, REF the GRCh38 Byte Genome's base), in
the Variant Table's order:

```text
1:817186:G:A
1:817341:A:G
...
```

That is what `opengwasdb build-indexed-subset --variant-list` reads for a 0.4.0
Store (`layouts/dense/indexed_subsets.py`, `_variant_list_identity`).

## Derivation

`tools/reference-resources/hapmap3-hg38/build_hm3_cpra.py` derives it from the
LDSC HapMap3 list (`w_hm3.snplist.gz`, `SNP A1 A2`, 1,217,311 rsids) through the
dbSNP 157 CPRA → rsid table (`reference/dbsnp/157/derived/cpra-rsids-v4b`) and the
GRCh38 Byte Genome (`reference/grch38/GRCh38.primary.bytes`), the pair every 0.4.0
build pins. Each rsid, followed through dbSNP's merges, is placed by the table;
at each placement ogquery's `to_cpra` forms the CPRA from A1/A2 against the Byte
Genome (the allele the genome carries is REF; a complement is never tried), and
the CPRA is kept only where dbSNP names it by that rsid. It runs in about two
minutes:

```sh
pixi run python tools/reference-resources/hapmap3-hg38/build_hm3_cpra.py \
    --output /data/opengwasdb/reference/hapmap3-hg38/hm3.grch38.cpra.txt \
    --counts /data/opengwasdb/reference/hapmap3-hg38/hm3.grch38.cpra.counts.json
```

| | rsids |
|---|---:|
| source | 1,217,311 |
| **named (= `row_count`)** | **1,216,321** |
| absent from dbSNP 157 | 98 |
| off the primary contigs (dbSNP places them only on alt/patch contigs) | 23 |
| several allele-compatible CPRAs | 0 |
| allele disagreement (neither A1 nor A2 is GRCh38's base at dbSNP's site) | 869 |

`1,216,321 + 98 + 23 + 0 + 869 = 1,217,311`. 224 named rsids were reached through
a dbSNP merge. Of the 869 allele disagreements, 867 are strand flips: the
complemented HapMap3 alleles give the CPRA dbSNP names by the rsid. They sit in
regions GRCh38 reverses relative to the builds HapMap3 was called on (chromosome
10: 243, 15: 180, 1: 161, 7: 104). ADR 0108 §4 never complements, so they are
counted rather than carried across. `provenance.json` lists every dropped rsid.

### Against the 0.3.0 ALID list

The 0.3.0 list had 1,206,903 ALIDs, with 10,385 rsids absent. It resolved each
rsid against one Store's axis (OGS-00009), not against dbSNP, so a variant that
Store lacked had no ALID. This list does not depend on a Store, so a Store that
lacks a variant reports it as the ordinary "absent" count `build-indexed-subset`
records. Compared as unordered allele pairs, 1,205,953 variants are in both
lists. 10,368 are new, almost all of them the 10,385 the OGS-00009 axis lacked.
950 of the old ALIDs are gone: the 144 on alt contigs (no CPRA exists off the
primary contigs) and about 806 strand-flipped sites, which the 0.3.0 axis carried
in the source's orientation.

## Verify a local copy

```sh
pixi run python tools/reference-resources/hapmap3-hg38/verify_hm3_resource.py --require-source
```

The verifier refuses loudly, naming the path and line, when the list is missing,
malformed, duplicated, not normal CPRAs, the wrong length, or does not match the
declared SHA-256. It also refuses when the source checksum or the reconciliation
does not balance. It applies ogquery's `parse_cpra`, the parse the engine applies.
It exits `0` with a one-line summary on success and `2` on refusal.

## Consumer contract

`default_hm3_declaration` (`src/manifest_generation/indexed_subsets.py`) and the
runtime check (`ogstores.resources`) read this declaration:

```text
resource_id            hapmap3-hg38
location               /data/opengwasdb/reference/hapmap3-hg38/hm3.grch38.cpra.txt
genome_build           GRCh38   ->  --reference-assembly GRCh38
row_count              1216321
checksums.cpra_sha256  16fea6269868f865ef6e610cde9cabdabdc2d8fc03aa354dde4df58b5c2eebba
```

On a reflinked copy of OGS-00015's 0.4.0 Store, `opengwasdb build-indexed-subset`
(v0.36.0) accepted the list: requested 1,216,321, resolved 1,130,626, absent
85,695, overflow-only 0, in 49 s. An independent count of the Store's
`variants.tsv.gz` `cpra` column found the same 1,130,626.
