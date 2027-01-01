- **The Analysis Catalog gives each Analysis a year, and says what the year is (#424).** Two columns are new:
  `year`, and `year_kind`, which is `published` (the paper's year in PubMed), `recorded` (the year in the source's
  record of a study with no PubMed ID) or `released` (the year the source released the collection: `ukb-b` 2018,
  MVP 2024, FinnGen R13 2026). The values come from three tables in `resources/annotations/years/`; no Store or
  bundle changes. `tools/fetch_publication_years.py` adds the year of papers that later bundles bring.
