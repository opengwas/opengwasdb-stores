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
| `author-deposits.tsv` | study whose authors deposited the same data under a licence they state | as the row below; `read_from` is the deposit's DOI |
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
| `CC-BY-4.0` | yes | yes | The authors' deposit. Users must credit the authors (§3(a)). |
| `CC-BY-NC-SA-4.0` | no | yes, non-commercially and under the same licence (§3(b)) | The authors' deposit. |
| `CC-BY-NC-ND-4.0` | no | no | The README: "LICENSE:CC-BY-NC-ND 4.0". Adaptations may be made privately, never shared (§2(a)(1)(B)). |
| `not-stated` | unclear | unclear | The Catalog points to the README, which names no licence. |
| `not-listed` | unclear | unclear | The Catalog answers HTTP 404: the study is no longer listed. |
| `unreviewed` | unclear | unclear | Set by the refresh for a README that is new or changed, until a reviewer reads it. |
| `OpenGWAS-owner-permission` | unclear | unclear | The owner's decision of 27 December 2026 that the legacy OpenGWAS studies may be redistributed ([#647](https://github.com/opengwas/opengwasdb-stores/issues/647#issuecomment-8130376157)). It says nothing of commercial use. |

`terms.tsv` quotes each in full, with where and when it was read.

## Authors' deposits

Some authors put the same summary statistics in a repository (Zenodo, Figshare,
Mendeley Data, Edinburgh DataShare, Apollo) under a licence they state, while
the GWAS Catalog's copy falls under terms that defer to them.
`author-deposits.tsv` holds that licence, and **its row takes the place of the
study's row in its collection's table**. The collection's table stays as it was
read, so a refresh never overwrites a deposit's licence. A study needs a row in
both.

A row is added only when:

1. **The deposit is the same data.** Effects and SEs of up to 60,000 variants
   are compared with the study's file, and with each other file of the deposit
   that could be it. The `note` gives the file and how many agree.
2. **The licence is the dataset's.** A paper's own CC BY licence does not cover
   its data.
3. **Nothing in the deposit contradicts it.** Its description, README and
   licence files are read. Extra requests of its users go in the `note`.

168 studies from 12 papers were checked on 28 and 29 December 2026: 161
`CC-BY-4.0`, 4 `CC0-1.0` and 3 `CC-BY-NC-SA-4.0`. Two more were left out:

- **ieu-a-1012** (plasma cortisol, https://doi.org/10.7488/ds/2113): the page
  says CC BY 4.0, but the README in the deposit allows non-commercial research
  only and no redistribution without registration.
- **GCST90006934** (type 2 diabetes, https://doi.org/10.5061/dryad.qnk98sfcg):
  the page says CC0, but the file could not be downloaded by script to compare.

The 35 Sinnott-Armstrong studies agree at about 95.5%, not 99% or more: in the
one looked at (GCST90019493), 92% of the variants missing from the Catalog's
copy are indels.

## How they were made

- **`gwas-catalog-ssf.tsv`**: 9,977 studies, all read on 28 December 2026: the
  3,910 GWAS Catalog studies published in OGS-00011 or planned for it, the
  1,052 other ready studies of its inventory
  (`gwas-catalog-ssf-eur-hybrid-2026-12-04`), so that a full generation finds
  every study it takes, and the 5,015 studies of the other Stores. The 10
  studies whose terms point to a README were reviewed by hand. Counts: 3,919
  `CC0-1.0`, 6,025 `EMBL-EBI-Terms-of-Use` (all 4,443 of Chen et al. 2023 among
  them), 7 `CORECT-academic`, 2 `CC-BY-NC-ND-4.0`, 1 `not-stated`
  (GCST90255677) and 23 `not-listed` (Venkatesh et al. 2025, GCST90483463 to
  483502 with gaps). Later reads added the studies an Increment or a new Store
  takes: on 1 January 2027, OGS-00032's 230 East Asian studies, all `CC0-1.0`,
  and the 339 other ready studies of its inventory, 286 `CC0-1.0` and 53
  `EMBL-EBI-Terms-of-Use`; and the 469 studies of
  Qin et al. 2022 in OGS-00036, all `CC0-1.0` (answers to all of these in `evidence-2027-01-01/`);
  on 2 January 2027, the 731 studies of Orru et al. 2020 in OGS-00039, the other
  3,273 of Sun et al. 2018 and the 486 of Shin et al. 2014, all
  `EMBL-EBI-Terms-of-Use` (answers in `evidence-2027-01-02/`).
- **`opengwas-ieu-ab.tsv`**: the 393 legacy studies on the splice list that are
  not out (`/data/opengwasdb/work/legacy-migration/splice-list.tsv`), each on
  the owner's permission.
- **`opengwas-legacy-eas.tsv`**: the 51 legacy studies of East Asian ancestry for
  OGS-00032, on the same permission.

The evidence is outside git, in `/data/opengwasdb/work/licences/`: the API
answers and README texts in `evidence-2026-12-28/`, and the deposits' records,
READMEs and comparisons in `author-deposits-2026-12-28/`.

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

  Only `yes` stays. On 29 December 2026 OGS-00011 keeps 2,749 of its 4,192
  Analyses and leaves out 12 (`no`) and 1,431 (`unclear`). A Store whose
  collection has no table leaves everything out as `not_recorded`.

## Published rows

OGS-00011's published `analyses.tsv`, in the bundle and in the Store, says
`EBI GWAS Catalog terms of use` on the rows published before December 2026. The
rows its splice added carry the licence their collection's table gave on 28
December, which for 113 of them an author's deposit has since replaced. The
Catalog, and so the Data API, shows the study's licence in both cases instead.
No supported route rewrites one column
of a published release: a rescale may change only the effect-scale columns
(`correction_review.EFFECT_SCALE_COLUMNS`, checked by the engine and the
registry), and the splice keeps each kept row as it is. The cells are corrected
when the release's rows are next written from the table (a rebuild, or a
metadata-only correction once #626's route can publish one); until then the
Catalog's licence is the one that holds.
