# Legacy OpenGWAS studies: a source of OGS-00011's shared EUR Hybrid

The legacy OpenGWAS studies (`ieu-a`, `ieu-b`) are one Source Collection,
`opengwas-ieu-ab`, that adds to OGS-00011 as a shared Hybrid Increment (ADR 0046,
opengwasdb-stores#647). The study files are the data session's GRCh38 copies under
`/data/opengwasdb/raw/gwas-ssf/`: lifted from the legacy GWAS-VCFs, merged for the
four ieu-a X-chromosome pairs, panel-filled when the VCF had no frequencies, and
repaired where a reviewed fault called for it. They are only read.

## One collection

The owner decided on 27 December 2026 that every legacy OpenGWAS study may be
redistributed ([#647](https://github.com/opengwas/opengwasdb-stores/issues/647#issuecomment-8130376157)).
So one collection holds them all, with terms `permitted` citing that comment. The
PGC and SSGAC studies among them, permitted earlier by the owner's confirmation of
26 December 2026 (ADR 0046 §6), keep that evidence: the terms text names it, and
`pgc-ssgac.tsv` lists those studies with the splice list's terms group, written by
`opengwas-legacy connectors`.

## Files

| File | What it is | Written by |
|---|---|---|
| `release-legacy-eur-hybrid.yaml` | the collection's release config: OGS-00011's shared settings word for word (`shared_hybrid: true`), its own Column Map defaults, terms and reviewed tables | hand, then `connectors` and `place-reviewed` keep its paths |
| `inputs/` | the dated, checksummed copy of the data session's lists (`inputs.meta.yaml` records each file's origin, sha256, rows and mtime) | `opengwas-legacy snapshot` |
| `not-imputed.json` | the splice list's `not_imputed yes` studies (ADR 0046 §3) | `opengwas-legacy connectors` |
| `pgc-ssgac.tsv` | the PGC and SSGAC studies, and their terms group | `opengwas-legacy connectors` |
| `direction-checks.tsv`, `effect-scale-decisions.tsv`, … | the data session's reviewed rows, checked and placed (`reviewed-rows.meta.yaml` records each) | `opengwas-legacy place-reviewed` |

The GWAS Catalog's reviewed tables (`../gwas-catalog-eur-hybrid/`) are never named
here: each collection of a shared Hybrid has its own (`collection_policy`).

## Commands

Every command runs from the repository root. In order:

```sh
# 1. Copy the data session's lists (splice list, pilot, triage, legacy metadata,
#    papers, the effect-scale screen) into inputs/, checksummed and dated.
pixi run opengwas-legacy snapshot

# 2. Write the Source Metadata Table and Acquisition Manifest (every file hashed
#    once, its chain followed back to its VCF, in parallel), point the config at
#    them, and write not-imputed.json and pgc-ssgac.tsv. About 30 s for 390 files.
pixi run opengwas-legacy connectors --workers 32

# 3. Freeze them into resources/inventories/ (the snapshot id is the date).
pixi run inventory-freeze --config resources/generators/opengwas-legacy-eur-hybrid/release-legacy-eur-hybrid.yaml

# 4. Place the data session's reviewed rows beside the config: each table's
#    columns must be the release's, its rows must parse, name only studies on the
#    splice list and, with a SHA256SUMS beside them, match it. Nothing is copied
#    unless every table passes; the config names each placed table.
pixi run opengwas-legacy place-reviewed --from /data/opengwasdb/work/legacy-migration/reviewed-rows/<folder>

# 5. Name every study the registry would hold, by what it lacks.
pixi run opengwas-legacy lacks --registry-root <a registry whose OGS-00011 declares shared_hybrid>
```

Refreshing after the data session changes its list is steps 1 to 3 (and 4 when it
has new rows): nothing depends on how many studies the list holds. A screen copy the
data session leaves beside its rows is checked against the snapshot's screen and
never placed; a disagreement asks for a new snapshot.

## What `lacks` reports

`lacks.tsv` has one row per study: `holds` names what the registry needs and does
not have, as the Increment's prepare stage would refuse it (no scale verdict for
the file's checksum, a repair with no `effect_scale_decisions` row), or as resolution
would exclude it (a panel-filled file with no `direction_checks` row for its sha256,
ADR 0046 §8), and the ADR 0046 §5 admission the registry cannot record yet (a
`Mixed` label). `notes` names what does not stop it: a trait with no ontology
term, a missing PubMed ID or author, a screen that holds its Top Hits, a sparse
file not on the not-imputed list. `ready.tsv` is the roster the rest makes.

## Adding to OGS-00011

OGS-00011's `release.yaml` must declare the shared Hybrid first. That is the
owner's decision; until then the Increment runs only against a scratch registry
copy, as `generate-candidate OGS-00011 --increment --selection <ready.tsv> --reason …
--collection-config resources/generators/opengwas-legacy-eur-hybrid/release-legacy-eur-hybrid.yaml
--registry-root <scratch>`.
