- **A single-ancestry Hybrid excludes an Analysis whose source label is mixed or
  names another ancestry, unless a reviewed row admits its file (#647, ADR 0046
  §5).** The exclusion is `ancestry_label_unreviewed`; the new reviewed table
  `release_policy.ancestry_admissions` names the file by sha256, with a source and
  reason. A published Analysis is not judged again.
- **A Source Metadata Table may carry `original_effect_scale`, the unit of the
  source's own effects (#647).** A collection that carries it reports that unit
  (ieu-b-38's `mmHg`) apart from the stored scale; a blank one is refused before
  resolution, never filled with a default. The legacy collection writes `not
  stated` where its source gives no unit, and fills a missing PubMed ID from the
  data session's reviewed `pmids.tsv`; `place-reviewed` leaves that table and
  `aliases.tsv` by name.
