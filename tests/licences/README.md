# Licence Tables test suite

Tests for each study's licence (#647): `ogstores.licences` (the tables under
`resources/annotations/licences/` and the commercial-safe listing,
`pixi run licences-left-out`) and the GWAS Catalog refresh
(`manifest_generation.providers.gwas_catalog.licences`, `pixi run licences-refresh`).

1. **The committed tables** are the read of 28 December 2026, by licence and
   commercial use, and a licence that defers to its data owner is `unclear`.
   The authors' deposits are the 168 checked against the studies' files.
2. **The contract**: a row that disagrees with its licence's terms, a licence
   `terms.tsv` does not name, a study in two collections and a stray table are
   refused; `resolve` says where a Catalog row's licence came from. An author's
   deposit takes the place of the collection's row, in a row already published
   with that licence too, and one for a study no collection has is refused.
3. **The refresh**, against a fake server: vanished and added studies are
   reported, a reviewed README keeps its licence until its checksum changes,
   an unread study leaves the table alone and a rerun asks only for it, and
   requests are one at a time and spaced. Over the 28 December evidence (on the
   build host only) it reproduces the committed table byte for byte.
4. **The listing** keeps only commercial use `yes`, and says why each other
   Analysis is left out.

Generation's use of the table is tested in `tests/phase-b-candidate`, the
Analysis Catalog's in `tests/catalog`, and the release config key in
`tests/release-config`.
