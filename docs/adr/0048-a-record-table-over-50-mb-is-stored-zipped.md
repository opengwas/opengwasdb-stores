# A record's table over 50 MB is stored zipped, and every other one as plain text

## Status

**Accepted** by the owner, Gibran Hemani (`explodecomputer`), on 2 January 2027. That day they
agreed to zip only the tables over 50 MB, rather than every one, and to include those of OGS-00037,
which this decision's pull request adds.

## Context

A Store's record is text in git: the Release Bundle's `analyses.tsv` and sidecars, the frozen Source
Inventory and its provenance, and the Source Connector's tables. Each has a row per Analysis, and a
molecular-QTL Store has very many: OGS-00037 has 111,890, and one Store of GTEx's eQTLs across 50
tissues will have 1,244,054. GitHub warns about a file over 50 MB and refuses one over 100 MB.
OGS-00037's largest table is 88 MB. GTEx's would be several of 300 MB to 1 GB.

Splitting the GTEx Store by tissue would avoid the limit, but the owner has ruled for one Store for
each QTL type. Git LFS would add a second place to fetch from, and a quota.

## Decision

1. **A record file whose text is over 50,000,000 bytes is stored gzipped, as `<name>.gz`.** Every
   other one stays plain. The writer decides from the size, so nobody chooses for each Store.
2. **A record names the plain file, and every sha256 and size it records is of the unzipped text.**
   Zipping a table, or a table that grows past the limit, changes no other record.
3. **A file is held in one form.** Both at once is refused: nothing says which is
   right. A write that is stopped while a table changes form leaves both, and writing it again leaves one.
4. **`ogstores.record_files` is the one place that knows this.** Code that reads or writes a record's
   table goes through it. The same text always gives the same zipped bytes.
5. **Existing Stores are not rewritten.** None has a table over the limit except OGS-00037.

It covers the tables above and the provenance file beside an inventory (`<snapshot>.meta.yaml`), and no
other file of a record: `build.yaml`, for one, is always plain. It does not cover a Store's own files, the working files under the Artifact Root or the Work Root, which
are not in git and stay plain, or a source file that is gzipped by its provider.

## Why not zip everything

Git already compresses what it stores: both INTERVAL records are 690 MB of text and pushed as 22 MB.
Zipping small tables would save nothing, would stop git storing a changed table as a difference from
the last one, and would hide from a reviewer which rows changed.

## Consequences

- GitHub shows no preview or row-by-row change of a zipped table. Read one with `zcat`, and compare
  two with `git diff --textconv` or by unzipping both.
- A zipped table can still pass 100 MB. At the ratio seen (20 to 50 times) its text would be over
  2 GB, and it would need another decision.
- An effect-scale correction (ADR 0046 §10) rewrites the bundle's `analyses.tsv` byte for byte from a
  marker. It refuses a zipped one. No Store that large has needed one.
- Snakemake compares an input's name with the one its last run recorded. A checkout that built a
  Store before its `analyses.tsv` was zipped therefore sees a changed input, and the release refuses
  to rebuild the published Store rather than doing so. `snakemake --cleanup-metadata` on the two
  `work/` files clears it. OGS-00037 is affected only in the checkout that built it.
- A tool outside this repository that reads `stores/<id>/analyses.tsv` by name must try `.gz` too.
