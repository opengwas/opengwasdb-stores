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
`opengwas-legacy refresh`.

## Files

| File | What it is | Written by |
|---|---|---|
| `release-legacy-eur-hybrid.yaml` | the collection's release config: OGS-00011's shared settings word for word (`shared_hybrid: true`), its own Column Map defaults, terms and reviewed tables | hand, then `refresh` and `place-reviewed` keep its paths |
| `inputs/<digest>/` | the checksummed copy of the data session's lists, named by the copies' checksums (`inputs.meta.yaml` records each file's origin, sha256, rows and mtime) | `opengwas-legacy refresh` |
| `inputs/<digest>/not-imputed.json` | the sparse studies (ADR 0046 §3): a targeted array (a legacy note naming Metabochip), the splice list's `not_imputed yes`, or the triage's not-imputed verdict. A low row count alone is not one, and the legacy `imputation_panel` `not imputed` describes the genotypes, not the file | `opengwas-legacy refresh` |
| `inputs/<digest>/pgc-ssgac.tsv` | the PGC and SSGAC studies, and their terms group | `opengwas-legacy refresh` |
| `ancestry-admissions.tsv` | the studies whose source label is mixed or names another ancestry, admitted by the owner by file checksum (ADR 0046 §5) | hand, citing the owner's decision |
| `direction-checks.tsv`, `effect-scale-decisions.tsv`, … | the data session's reviewed rows, checked and placed (`reviewed-rows.meta.yaml` records each) | `opengwas-legacy place-reviewed` |
| `score-declarations.tsv` | the ten studies whose file has an `info` column. Increment 0001 was built without it, so nine of them hold variants under the 0.6 floor until they are rebuilt (`ieu-b-5115` has none) | hand |

The GWAS Catalog's reviewed tables (`../gwas-catalog-eur-hybrid/`) are never named
here: each collection of a shared Hybrid has its own (`collection_policy`).

## Commands

Every command runs from the repository root. In order:

```sh
# 1. Refresh the copy of the data session's lists (splice list, pilot, triage,
#    legacy metadata, papers, the effect-scale screen), the Source Metadata Table
#    and Acquisition Manifest, and the frozen inventory, together. Each is written
#    beside the old one; the config is pointed at the new set in one step once
#    all are written, so an interruption leaves the old set as it was. The
#    snapshot id is opengwas-ieu-ab-<digest> of the inputs and both connectors:
#    a changed list is a new id, the same content the same id.
#    --screen <file> takes the effect-scale screen from that file instead of the one
#    under reviewed-rows/legacy/ (a screen the data session has not placed yet);
#    inputs.meta.yaml records where it came from.
pixi run opengwas-legacy refresh --workers 64

# 2. Place the data session's reviewed rows beside the config: each table's
#    columns must be the release's, its rows must parse, name only studies on the
#    splice list and, with a SHA256SUMS beside them, match it. Nothing is copied
#    unless every table passes; the config names each placed table. A later
#    --from's row replaces an earlier one's for the same study.
pixi run opengwas-legacy place-reviewed --from <legacy-migration>/reviewed-rows/pilot/legacy \
    --from <legacy-migration>/reviewed-rows/legacy

# 3. Name every study the registry would hold, by what it lacks.
pixi run opengwas-legacy lacks --registry-root <a registry whose OGS-00011 declares shared_hybrid> --out-dir <dir>
```

The lineage checks hash every file once (about 400 GB the first time) and keep
the hashes by path, size and modification time, so a later refresh reads only
what changed. A screen copy the data session leaves beside its rows is checked
against the snapshot's screen and never placed; a disagreement asks for a refresh.
`aliases.tsv` (the data session's successor map) and `pmids.tsv` (read through
the snapshot instead) are left by name and recorded as left; any other unknown
table is refused.

## What `lacks` reports

`lacks.tsv` has one row per study: `holds` names what the registry needs and does
not have, as the Increment's prepare stage would refuse it (no scale verdict for
the file's checksum, a repair with no `effect_scale_decisions` row), or as resolution
would exclude it (a panel-filled file with no `direction_checks` row for its sha256,
ADR 0046 §8), a source label that is mixed or names another ancestry with no
`ancestry_admissions` row for its file (ADR 0046 §5), Top Hits the screen holds
with no hits decision, and case-control counts. `notes` names what does not stop
it: a unit of the original effects the source does not state (written `not
stated`), a trait with no ontology term, a missing PubMed ID or author, a file
with few rows that nothing designates not imputed, and cases and controls that
do not add up to the recorded total (ieu-a-1019, ieu-a-1233, ieu-b-4877, ieu-b-69),
which the data session settles, not a rule. A file whose `n` the screen flags
against its recorded total is a hold until `sample-size-overrides.tsv`,
`sample-size-column-exclusions.tsv` or `sample-size-confirmations.tsv` (both right, for
those bytes), placed like any reviewed table, settles it. A screen made before the check
(no `n_status`) holds every new study as out of date until it is screened again. `ready.tsv` is the roster the rest makes.

## Adding to OGS-00011

OGS-00011's `release.yaml` must declare the shared Hybrid first. That is the
owner's decision; until then the Increment runs only against a scratch registry
copy, as `generate-candidate OGS-00011 --increment --selection <ready.tsv> --reason …
--collection-config resources/generators/opengwas-legacy-eur-hybrid/release-legacy-eur-hybrid.yaml
--registry-root <scratch>`.
