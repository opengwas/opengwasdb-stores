# Licence Tables

Each study's licence, one table per Source Collection (#647). The owner decided
on 27 December 2026 to keep every study for now and record every licence and
ambiguity, because there will be a version of a Store that is safe for
commercial use
([#647](https://github.com/opengwas/opengwasdb-stores/issues/647)). Until then
every GWAS Catalog row said `EBI GWAS Catalog terms of use`, which is wrong for
most.

`ogstores.licences` reads these files and holds them to the contract below.

| File | One row per | Columns |
|---|---|---|
| `terms.tsv` | licence identifier | `licence`, `name`, `url`, `commercial_use`, `share_adaptations`, `read_from`, `read_on`, `quote` |
| `collections.tsv` | Source Collection with a table | `source_collection_id`, `blanket_license` (the text its release configs wrote before the table), `note` |
| `<source_collection_id>.tsv` | study, by the source's id | `analysis_id`, `licence`, `licence_url`, `read_from`, `read_on`, `commercial_use`, `share_adaptations`, `evidence_sha256`, `note` |

`commercial_use` and `share_adaptations` are `yes`, `no` or `unclear`, and a
study's are always its licence's in `terms.tsv`. **`share_adaptations`** is
whether the licence lets anyone *share* material adapted from the data (a
harmonised Store is such material), not whether they may make it: CC BY-NC-ND
4.0 allows adaptations for private, non-commercial use and forbids sharing them
([§2(a)(1)(B)](https://creativecommons.org/licenses/by-nc-nd/4.0/legalcode.en#s2a1):
"produce and reproduce, but not Share, Adapted Material for NonCommercial
purposes only"), so it is `no`. **Nothing here decides what a licence
does not say:** a licence that does not settle a question is `unclear`.
`evidence_sha256` is the sha256 of the README the licence was read from, where
it was one.

## The licences

| Licence | Commercial use | Share adaptations | What it rests on |
|---|---|---|---|
| `CC0-1.0` | yes | yes | The Catalog's `terms_of_license`. FAQ: "released under the Creative Commons CC0 1.0 Public Domain Dedication, unless otherwise specified". |
| `EMBL-EBI-Terms-of-Use` | unclear | unclear | Files submitted before March 2021. The terms defer to the data owner: "no additional restrictions on the use or redistribution of the data ... other than those provided by the original data owners". The owners' terms are not recorded. |
| `CORECT-academic` | no | yes, non-commercially (§2(a)(1): "Share Adapted Material for NonCommercial purposes only") | The README: "Use will be subject to the ACADEMIC LICENSE. These data may not be used by for-profit entities." A modified CC BY-NC 4.0. |
| `CC-BY-NC-ND-4.0` | no | no | The README: "LICENSE:CC-BY-NC-ND 4.0". Adaptations may be made privately, never shared (§2(a)(1)(B)). |
| `not-stated` | unclear | unclear | The Catalog points to the README, which names no licence. |
| `not-listed` | unclear | unclear | The Catalog answers HTTP 404: the study is no longer listed. |
| `unreviewed` | unclear | unclear | Set by the refresh for a README that is new or changed, until a reviewer reads it. |
| `OpenGWAS-owner-permission` | unclear | unclear | The owner's decision of 27 December 2026 that the legacy OpenGWAS studies may be redistributed ([#647](https://github.com/opengwas/opengwasdb-stores/issues/647#issuecomment-8130376157)). It says nothing of commercial use. |

`terms.tsv` quotes each in full, with where and when it was read.

## How they were made

- **`gwas-catalog-ssf.tsv`**: 4,962 studies: the 3,910 GWAS Catalog studies
  published in OGS-00011 or planned for it, first read on 27 December 2026,
  and the 1,052 other ready studies of its inventory
  (`gwas-catalog-ssf-eur-hybrid-2026-12-04`), so that a full generation finds
  every study it takes. All were read again by the refresh below on 28
  December, when a record was first checked to be its study's own; no licence
  of the 3,910 changed. The 10 studies whose terms point to a README were
  reviewed by hand. Counts: 3,464 `CC0-1.0`, 1,465 `EMBL-EBI-Terms-of-Use`, 7
  `CORECT-academic`, 2 `CC-BY-NC-ND-4.0`, 1 `not-stated` (GCST90255677) and
  23 `not-listed` (Venkatesh et al. 2025, GCST90483463 to 483502 with gaps).
- **`opengwas-ieu-ab.tsv`**: the 393 legacy studies on the splice list that are
  not out (`/data/opengwasdb/work/legacy-migration/splice-list.tsv`), each on
  the owner's permission.

The API answers and the README texts are the evidence, outside git:
`/data/opengwasdb/work/orchestrate/opengwasdb-stores-643/licences/evidence-2026-12-28/`
(the 27 December answers, which predate the checks, are beside it in
`evidence-2026-12-27/`).

## Refreshing the GWAS Catalog's table

```sh
pixi run licences-refresh --work /data/opengwasdb/work/licences/<date>
pixi run licences-refresh --work <dir> --from-store OGS-00024 --add ids.txt
```

It reads every study the table holds, plus any added (`--add`, ids one per
line or a TSV with an `analysis_id` column, alone or among others;
`--from-store`, a Store's admitted GWAS Catalog studies), and writes
`<work>/changes.tsv`: each study `added`, `vanished`, `reappeared`, whose
`licence` changed, whose README changed (`evidence`), or left `unread`.

- **Resumable.** Each answer is kept under `--work` as it arrives; rerun with
  the same `--work` and only what is missing is asked for. The table is
  rewritten only once every study is read, and the command exits 3 until then.
- **Gentle.** One request at a time, `--delay` seconds apart on the API
  (default 1) and `--file-delay` on the file server (default 12), which refuses
  frequent requests; a refused request waits longer each time, and as long as
  `Retry-After` asks.
- **README licences are reviewed, never guessed.** A study keeps its reviewed
  licence while its README's sha256 is the reviewed one. A new or changed
  README makes it `unreviewed`: read the README kept under
  `<work>/readme/<study>/`, then set its row's licence, note and checksum.
- **A failure is never an answer.** A study record must carry the study's own
  `accession_id`, and a README directory, and each file it lists, must answer
  200. Anything else (an error object sent with HTTP 200, another study's
  record, a 404 from anything but the study service) leaves the study `unread`
  and nothing is kept, so a rerun asks again. Only the study service's own 404
  ("Studies with Accession Id: … not found") makes a study `vanished`.
- `--dry-run` reports and leaves the table as it is.

## Where they are read

- **Generation** writes every row's `license` from the table its release config
  names (`source_collection.licences`), and refuses a study with no row before
  anything is resolved. Only the rows a run takes need one: every ready study
  of a full generation, and an Increment's roster (each collection's share of
  it). OGS-00011's config (`release-eur-hybrid-full.yaml`) names
  `gwas-catalog-ssf.tsv` and the legacy collection's
  (`release-legacy-eur-hybrid.yaml`) names `opengwas-ieu-ab.tsv`, so the
  splice's new rows carry their licences.
- **The Analysis Catalog** shows each row's licence and commercial use, from the
  table where the Store's own cell is its collection's blanket text, and says
  which (`license_source`: `analyses.tsv` or `licence_table`).
- **What a commercial-safe Store would leave out**, by Store:

  ```sh
  pixi run licences-left-out --summary          # one line per Store
  pixi run licences-left-out OGS-00011          # each Analysis, with its licence and reason
  ```

  Only `yes` stays. On 28 December 2026 OGS-00011 keeps 2,357 of its 3,317
  Analyses and leaves out 7 (`no`) and 953 (`unclear`: 930 under the EMBL-EBI
  Terms of Use and the 23 no longer listed). A Store whose collection has no
  table leaves everything out as `not_recorded`.

## Published rows

OGS-00011's published `analyses.tsv`, in the bundle and in the Store, still
says `EBI GWAS Catalog terms of use` on every row. The Catalog, and so the Data
API, shows the study's licence instead. No supported route rewrites one column
of a published release: a rescale may change only the effect-scale columns
(`correction_review.EFFECT_SCALE_COLUMNS`, checked by the engine and the
registry), and the splice keeps each kept row as it is. The cells are corrected
when the release's rows are next written from the table (a rebuild, or a
metadata-only correction once #626's route can publish one); until then the
splice's Release Erratum should say that the Catalog's licence is the one that
holds.
