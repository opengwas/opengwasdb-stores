# Effect-scale review of OGS-00033 (AFR Hybrid)

These are the papers and source files read for the OGS-00033 Analyses the effect-scale screen held (#643). It is part of one review with OGS-00032's; `../../gwas-catalog-eas-hybrid/effect-scale-review/README.md` describes both and their columns.

| File | What |
|---|---|
| `review.tsv` | 25 Analyses: the review's verdict and evidence, then the owner's decision and where it is recorded |
| `rescale-ogs-00033.tsv` | the 11 Analyses approved for `opengwasdb rescale-effects`: 5 `undo_sd`, 5 `linear_0_1` and 1 `label_only` |

The owner, Gibran Hemani (`explodecomputer`), decided these on #643 on 27 December 2026:

- `rescale:<basis>`: 11 Analyses, of the 23 approved for OGS-00032 and OGS-00033.
- `remove`: Bentley's 6 joint tests, GCST90570645 to GCST90570657.
- `undecided`, 8 Analyses with no decision in #643's comments:
  - GCST90301363, whose case counts give linear factors of 4.37 and 4.25;
  - the review's seven `fine_as_is`: GCST90101741 to GCST90101744, GCST90624802, GCST90624803 and GCST90692089.

Publishing needs its own approval, in a release after OGS-00011's.

`rescale-effects --plan` with opengwasdb 0.47.0, read-only against the live Store (`/data/opengwasdb/stores-0.4.0/OGS-00033`), accepts all 11 rows in 0.2 s.
