# Effect-scale review of OGS-00032 (EAS Hybrid)

These are the papers and source files read for the OGS-00032 Analyses the effect-scale screen held (#643). The OGS-00033 review is in `../../gwas-catalog-afr-hybrid/effect-scale-review/`, and the OGS-00004 and OGS-00005 review is in `../../gwas-catalog-eur-hybrid/effect-scale-review/review-ogs-00004-00005.tsv`. All three are one review, `papers-review/R4` in the #643 run, split by generator. Each was checked again against the papers and files before the owner decided. The rules are ADR 0046 §9 and §10.

| File | What |
|---|---|
| `review.tsv` | 58 Analyses: the review's verdict, scale, basis, counts and their source, model, a quote and where it is, a numeric check and a reason, then the owner's decision and where it is recorded |
| `rescale-ogs-00032.tsv` | the 12 Analyses approved for `opengwasdb rescale-effects`, in the format it reads |
| `z-to-beta-spec.tsv` | for each of the 24 Z-score Analyses (GCST90278651 to GCST90278674): where Z is, whether N is per variant, the frequency column and what is known of its origin, and the rows the formula can't use. It specified the `z_to_beta` repair of `repair-source` |

`verdict` is what the review proposed. `owner_decision` is what Gibran Hemani (`explodecomputer`) decided on #643 on 27 December 2026, and `decision_source` names the comment. Each other Store is its own release after OGS-00011, and each still needs its own approval.

- `rescale:<basis>`: 12 Analyses, of the 23 approved for OGS-00032 and OGS-00033. The counts of GCST90435439 to GCST90435448 are estimated from the SEs.
- `correct_counts`: Hirata's 20 menstruation traits (GCST006636 to GCST006654, and GCST006657). Their scale is right, but the Store holds the discovery stage's counts for a file of both stages. No table here applies them yet.
- `rebuild:z_to_beta`: the 24 Z-score Analyses. They are converted with beta = z / sqrt(2p(1-p)(n + z²)) and SE = 1 / sqrt(2p(1-p)(n + z²)), labelled as estimated from Z-scores. The owner's later comment says to convert from `beta`, the allele-adjusted Z, not from `Zscore`. Against the same study's own Taiwan Biobank deposits, allele for allele, the converted betas are 1.28 and 1.36 times TWB's for height (rs12541381, rs3817428), 0.90 and 1.10 for triglycerides (rs1260326, rs328), and 0.95 and 0.90 for urate (rs2231142, rs1014290). No single explanation of these ratios is established.
- `undecided`: GCST90002237 and GCST90002243. Their SE and P come from different analyses, so `se_from_p` is wrong. The 1% MAF floor the owner chose for their European siblings has not been decided for these two.

`rescale-effects --plan` with opengwasdb 0.47.0, read-only against the live Store (`/data/opengwasdb/stores-0.4.0/OGS-00032`), accepts all 12 rows in 0.3 s.
