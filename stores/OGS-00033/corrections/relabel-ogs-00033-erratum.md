# Release Erratum: OGS-00033, effect scales and labels corrected for 20 studies (#643)

Not published yet. This line is replaced by the release and its date when it is.

## What was wrong
A build divides a study's effects by the trait's standard deviation (SD), which it estimates from the study's standard errors (SEs). That estimate assumes an ordinary effect of one allele. For an interaction, the SE also depends on how common the exposure is, so the estimate is not the trait's SD and the stored effects were in no usual unit. The Store also did not say which effects are interactions.

The release was built again from the source files with each study on its corrected scale, together with a repair of A/T and C/G variants that is described separately. The scale correction alone multiplies beta and SE by one factor in each of the 20 studies. The factors run from 0.918 to 9.71, and Z-scores and P-values do not change for it.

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
- The blood pressure SDs come from 10,772 people. The same paper's own main effects imply SDs within 15% of them.
- The lipid SDs pool two African cohorts each.
- The six blood pressure studies labelled "2df" hold the genetic main effect, and the seven lipid ones the interaction. This was judged from the matching European files.
- The sputum mucin study (GCST90269923) has 132 people. That its effect is a main effect is judged from its SEs.

## What to do with old results
Anything computed from the beta or SE of the 20 rescaled studies should be recomputed. An old effect can be converted: new effect = old effect × factor, and the same for SE. The factors are listed below. At a variant that the A/T and C/G repair changed, take the new release's value instead of converting. An interaction's effect is the change in the allele's effect with the exposure, not the allele's effect on the trait.

## What the scale correction does not change
Z-scores, P-values, allele frequencies, sample sizes, the variants held and which are Top Hits. No study is removed. The A/T and C/G repair changes some of these at the variants it covers.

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
