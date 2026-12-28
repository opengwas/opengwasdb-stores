- **Each study's licence is recorded, and what a commercial-safe Store would leave out can be
  listed (#647).** `resources/annotations/licences/` holds one table per Source Collection: the
  licence (`CC0-1.0`, `EMBL-EBI-Terms-of-Use`, `CORECT-academic`, `CC-BY-NC-ND-4.0`, `not-stated`,
  `not-listed`, `OpenGWAS-owner-permission`), where and when it was read, and whether it allows
  commercial use and whether adaptations may be shared (`share_adaptations`: `yes`, `no` or
  `unclear`). The GWAS Catalog's 4,962 studies (OGS-00011's 3,910 and every other ready study of
  its inventory), read on 28 December 2026, are 3,464 CC0, 1,465 under the EMBL-EBI Terms of Use
  (`unclear`: they defer to the data owner), 9 non-commercial, 1 with no licence stated and 23 no
  longer listed; the 393 legacy studies rest on the owner's permission. `pixi run
  licences-refresh` re-reads the Catalog gently and resumably and reports what changed, including
  studies that vanish; a failed read is left unread, never recorded. A release config's
  `source_collection.licences` makes generation write `license` from the table and refuse a study
  it takes with none (an Increment takes only its roster); OGS-00011's config and the legacy
  collection's do. The Analysis Catalog gains `license_commercial_use` and `license_source`, and
  shows the table's licence where a published cell is the old blanket text; it refuses to build
  with uncommitted changes to the tables. `pixi run licences-left-out` lists, by Store, what a
  commercial-safe copy would leave out: OGS-00011 keeps 2,357 of 3,317.
