# Release Erratum: OGS-00033, effect scales and labels corrected for 20 studies (#643)

Published on 31 December 2026 at 20:26 UTC as release OGS-00033-r3-completed, replacing OGS-00033-r2-completed (opengwasdb 0.57.2).

## What was wrong
A build divides a study's effects by the trait's standard deviation (SD), which it estimates from the study's standard errors (SEs). That estimate assumes an ordinary effect of one allele. For an interaction, the SE also depends on how common the exposure is, so the estimate is not the trait's SD and the stored effects were in no usual unit. The Store also did not say which effects are interactions.

The release was built again from the source files with each study on its corrected scale, together with a repair of A/T and C/G variants that is described separately. The scale correction alone multiplies beta and SE by one factor in 20 studies. The factors run from 0.918 to 9.71. Observed Z-scores and P-values do not change for it.

## What changes

| Studies | Count | Change | Factors |
|---|---:|---|---|
| Blood pressure, CRP and body fat interactions | 12 | Now divided by an SD from a matching study, or from the same paper's own studies without an interaction. Each row names it. | 0.918 to 3.2 |
| Lipid interactions | 7 | Now divided by an SD from the paper's own table of cohorts. | 2.62 to 9.71 |
| Interactions whose trait SD is not published | 1 | Now in the paper's own unit (`source_units`, named in `effect_unit`). | 1.92 |

The evidence for each study is in [the table](relabel-ogs-00033.tsv).

The new labels are `effect_type`, `effect_exposure`, `effect_exposure_unit`, `effect_unit` and `effect_derivation` ([ADR 0047](../../../docs/adr/0047-effects-carry-a-scale-a-type-and-a-derivation.md)). Blank means not recorded.

## How sure the new scales are
- An SD from a matching study is an estimate. If it is 10% too large, every converted effect is 10% too small.
- The blood pressure SDs come from 10,772 people. The same paper's own main effects from its models with depressive symptoms as a score imply SDs of 21.3 mmHg systolic, 12.3 diastolic and 14.9 pulse pressure, all within 15% of them. Main effects from models with depressive symptoms as yes or no describe only the people without them, and imply SDs up to 35% larger. Its cohorts' unadjusted SDs pool to 21.5, 12.2 and 15.6. Pulse pressure is the least certain: its SD could be up to 20% larger than the 13.0 used, and its effects then up to 17% smaller.
- The lipid SDs pool two African cohorts each. For LDL these are the two whose SD in the paper's table is at least 30 mg/dL; the others, 13.5 to 27.5, are too small to be the SD of LDL among adults. With them the SD would be 24.4 instead of 41.5, and the LDL effects 70% larger.
- The six blood pressure studies labelled "2df" hold the genetic main effect, and the seven lipid ones the interaction. This was judged from the matching European files.
- The sputum mucin study (GCST90269923) has 132 people. That its effect is a main effect is judged from its SEs. The paper says its trait was log-transformed and not to which base.

## What to do with old results
Anything computed from the beta or SE of the 20 rescaled studies should be recomputed. At a variant the study itself reported, an old effect can be converted: new effect = old effect × factor, and the same for SE, to within rounding. The factors are listed below. Two kinds of result must be fetched again and not converted: imputed ones, which are fitted again, and any at a variant that the A/T and C/G repair changed. An interaction's effect is the change in the allele's effect with the exposure, not the allele's effect on the trait.

## What the scale correction does not change
Observed Z-scores and P-values, allele frequencies, sample sizes and the variants held. No study is removed. Imputed Z-scores, P-values and Top Hits can change, because imputation is fitted again on the repaired variants. The A/T and C/G repair changes more at the variants it covers.

## The 20 studies
- **Blood pressure, CRP and body fat interactions:** GCST90809371, GCST90809372, GCST90809373, GCST90809383, GCST90809384, GCST90809385, GCST90809410, GCST90809411, GCST90809412, GCST90809416, GCST90809417, GCST90809418
- **Lipid interactions:** GCST90570645, GCST90570647, GCST90570649, GCST90570651, GCST90570653, GCST90570655, GCST90570657
- **Interactions whose trait SD is not published:** GCST90269923

## Factors

| Study | New effect = old effect × |
|---|---:|
| GCST90269923 | 1.92149 |
| GCST90570645 | 8.27126 |
| GCST90570647 | 3.08433 |
| GCST90570649 | 2.61653 |
| GCST90570651 | 7.10193 |
| GCST90570653 | 3.2439 |
| GCST90570655 | 9.70515 |
| GCST90570657 | 3.52802 |
| GCST90809371 | 1.1282 |
| GCST90809372 | 1.35332 |
| GCST90809373 | 1.14159 |
| GCST90809383 | 2.78439 |
| GCST90809384 | 3.20493 |
| GCST90809385 | 2.77849 |
| GCST90809410 | 0.917927 |
| GCST90809411 | 1.14912 |
| GCST90809412 | 0.967299 |
| GCST90809416 | 0.945222 |
| GCST90809417 | 1.18775 |
| GCST90809418 | 0.997378 |
