# Year Tables

The year the Analysis Catalog shows for each Analysis (`analysis_catalog.years`). No Store records one, so no
Store is rebuilt for a change here.

- `publications.tsv`: the year PubMed cites each paper by, which can be later than the day it was first online.
  After a bundle brings new papers, run `python3 tools/fetch_publication_years.py` and commit the table. Until then
  those Analyses have no year.
- `studies.tsv`: 65 legacy studies of OGS-00011 with no PubMed ID, by the year in their legacy OpenGWAS record.
- `releases.tsv`: collections with no PubMed IDs, by the year their source released them.
  - `ukb-b`: 2018, the year in the legacy records of 2,511 of its 2,514 studies. The other three have no legacy
    record and are of the same collection.
  - MVP (OGS-00012 to OGS-00016): 2024. These are the files of dbGaP study phs002453, published with PubMed 39024449
    in July 2024. They are not the later phs001672 files.
  - FinnGen R13: 2026, when that release became public.

A study row whose Analysis has gone from its Store, or a release row that fits none, refuses the Catalog build
(`docs/spec/analysis-catalog.md`), and a test checks both against the committed bundles.
