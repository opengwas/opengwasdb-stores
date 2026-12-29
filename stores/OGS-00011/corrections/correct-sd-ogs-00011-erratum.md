# Release Erratum: OGS-00011, the standard deviation corrected for 114 studies (#647)

Published on 29 December 2026 at 22:43 UTC as release OGS-00011-s-20261229T223429Z, replacing b690887a-42b7-40a6-b440-8df30505e4c1 (opengwasdb 0.52.2).

## What was wrong
OGS-00011 stores the effects of continuous traits per standard deviation (SD) of the trait. Where a study did not publish its trait's SD, the build estimated it from the study's standard errors (SEs), allele frequencies and sample size. For 114 studies that estimate was wrong, so their effect sizes (beta) and SEs are too small or too large by one factor per study. The Z-scores and P-values are right.

- **For 106 studies, the SD was estimated at the wrong sample size.** The build used the study's recorded total, but the study's own file gives fewer people for each variant, or more. With the file's N, the SEs imply an SD close to 1, as expected for a trait the study standardised. One of the 106, ieu-a-1006, reported no allele frequencies, so its SD was estimated from those of OGL-00007, the European panel the release was completed on. It is corrected from the same panel's frequencies, as they give the same SD in every frequency band (the orchestrator's ruling of 28 December 2026, carrying out the owner's approval).
- **For 4 studies, the SD was estimated mostly from rare variants**: GCST90000063, GCST90000065, GCST90000066 and GCST90824165. Those variants' SEs are larger than their sample size explains, which pulled the estimate up.
- **For 4 studies, both causes apply**: GCST005348, GCST90267571, GCST90267572 and GCST90267577. Their files' N is lower than the recorded total, and rare variants account for the rest.

Each study's SD is now measured again from its own stored SEs at each variant's own N, over variants with a minor allele frequency of at least 10% only. The new effect is the old effect times the study's factor, and so is the new SE.

- The factors run from 0.649 to 3.170, with a median of 1.205.
- **Two studies' effects were too large**, so they are now made smaller: GCST004488 (factor 0.649) and GCST006679 (0.650). Both recorded a total of 527, while their files give about 1,268 people for each variant.
- **The other 112 were too small**: 18 by a factor of 1.5 or more, 93 by between 1.1 and 1.5, and 1 by less than 1.1 (GCST90013422, 1.056).

### Where the sample sizes come from
- **Six studies' files give one N on every row, and that N is the one used**: GCST90013422 19,705, GCST90267986 86,462, GCST90429834 431, GCST90429837 343, GCST90429838 399 and GCST90590320 22,778. These N come from the studies' own source files (their `n` column).
- **For five of them, the Store still reports the larger recorded total as the sample size.** Their effects and SEs are now right, but the Store's N for them is too high. Anyone who uses N with these studies (for example in LD score regression, meta-analysis weights, or a conversion between scales) should use the file's N:

  | study | Store's sample size | the file's N | why they differ |
  |---|---|---|---|
  | GCST90013422 | 21,907 | 19,705 | the paper states 19,705 |
  | GCST90429834 | 610 | 431 | the paper studied 610 people; its model leaves out zero counts |
  | GCST90429837 | 610 | 343 | as GCST90429834 |
  | GCST90429838 | 610 | 399 | as GCST90429834 |
  | GCST90590320 | 37,589 | 22,778 | the paper gives only "up to 37,589" |

- **GCST90267986 (cystatin C production) is different.** 381,764 people were studied, and the Store keeps that as its sample size. Its file's 86,462 is not a number of people: it is the effective sample size the authors calculated for a Genomic SEM latent trait. The SD at that effective size is 0.997, so this study's corrected effects are within 0.3% of those the authors reported.
- **GCST90824165's file has no N column.** Its recorded total, 10,723, is kept: it is the sum of the four samples its file's metadata lists. Its fault was the rare variants, not its N.
- The other 107 studies keep a per-variant N in the Store, which is used variant by variant.

No study's recorded total sample size changes.

## What to do with old results
Anything computed from the beta or SE of these 114 studies before this release should be recomputed: MR estimates, meta-analyses, effect comparisons and polygenic scores. Old effects can be converted with the factor each study's correction records: new effect = old effect × factor, and the same for SE. The factor is listed per study in the Store's `manifest.json` (`provenance.effect_rescale`) and in the Validation Record.

## What does not change
- **For every study:** Z-scores, P-values, allele frequencies, total sample sizes, the variants held, and which variants are Top Hits. Results that used only Z or P do not change: association signals, Top Hits, clumping, and colocalisation by P-value.
- **For the 114:** `original_sd` and its dispersion change in `analyses.tsv`; nothing else in their rows does.
- **For the other 4,078 studies nothing stored changes.** (checked on the published release: their rows and all 98.4 billion of their stored SE cells read back with the same bits; 1,267 of the release's 40,957 files were rewritten: 1,262 SE shards, `analyses.tsv`, the two manifests, the HapMap 3 subset's metadata and the overview page.)

## The 114 studies
GCST004488, GCST005314, GCST005348, GCST006679, GCST90000063, GCST90000065, GCST90000066, GCST90011994, GCST90011995, GCST90011996, GCST90011997, GCST90011998, GCST90011999, GCST90012000, GCST90012001, GCST90012002, GCST90012004, GCST90012005, GCST90012006, GCST90012007, GCST90012008, GCST90012009, GCST90012010, GCST90012011, GCST90012012, GCST90012013, GCST90012014, GCST90012015, GCST90012016, GCST90012017, GCST90012018, GCST90012019, GCST90012020, GCST90012021, GCST90012022, GCST90012023, GCST90012024, GCST90012025, GCST90012026, GCST90012027, GCST90012028, GCST90012029, GCST90012030, GCST90012031, GCST90012032, GCST90012033, GCST90012034, GCST90012035, GCST90012036, GCST90012037, GCST90012038, GCST90012039, GCST90012040, GCST90012041, GCST90012042, GCST90012043, GCST90012044, GCST90012045, GCST90012046, GCST90012047, GCST90012048, GCST90012049, GCST90012050, GCST90012051, GCST90012052, GCST90012053, GCST90012054, GCST90012055, GCST90012056, GCST90012057, GCST90012058, GCST90012059, GCST90012060, GCST90012061, GCST90012062, GCST90012063, GCST90012064, GCST90012065, GCST90012066, GCST90012067, GCST90012068, GCST90012069, GCST90012070, GCST90012071, GCST90012072, GCST90012073, GCST90012074, GCST90012075, GCST90012076, GCST90012077, GCST90012078, GCST90012079, GCST90012080, GCST90012081, GCST90012082, GCST90012083, GCST90013422, GCST90017139, GCST90017140, GCST90239655, GCST90267571, GCST90267572, GCST90267577, GCST90267986, GCST90429834, GCST90429837, GCST90429838, GCST90435416, GCST90446644, GCST90461907, GCST90590320, GCST90824165, GCST90860858, ieu-a-1006.
