# Release Erratum: OGS-00011, effect scales and labels corrected for 197 studies (#643)

Not published yet. This line is replaced by the release and its date when it is.

## What was wrong
A build divides a study's effects by the trait's standard deviation (SD), which it estimates from the study's standard errors (SEs). That estimate assumes an ordinary effect of one allele. For an interaction, the SE also depends on how common the exposure is, so the estimate is not the trait's SD and the stored effects were in no usual unit. Some other studies were stored on the wrong scale, such as a yes or no trait stored per SD. The Store also did not say which effects are interactions or come from MTAG.

The correction multiplies beta and SE by one factor in 130 studies. The factors run from 0.0117 to 5.46. The other 67 change only in their labels. Z-scores and P-values do not change.

## What changes

| Studies | Count | Change | Factors |
|---|---:|---|---|
| Interactions whose authors standardised the trait | 28 | Now per SD of the trait as the authors standardised it. | 0.0117 to 2.12 |
| Child brain volumes by early life stress | 32 | Now per SD. The paper does not say the volumes were standardised; the evidence is the size of their standard errors, as for the same paper's 16 studies without an interaction. | 0.6 to 0.876 |
| Blood pressure, CRP and body fat interactions | 21 | Now divided by an SD from a matching study, or from the same paper's own studies without an interaction. Each row names it. | 0.568 to 3.33 |
| Lipid interactions | 18 | Now divided by an SD from the paper's own table of cohorts. | 2.41 to 5.46 |
| Interactions whose trait SD is not published | 21 | Now in the paper's own unit (`source_units`, named in `effect_unit`). | 0.145 to 3.75 |
| Disease and survival interactions | 6 | Labelled as an interaction, or as a main effect from an interaction model. No number changes. | 1 |
| Yes or no traits, ordered categories and survival | 13 | Now log odds, log hazard or a probability, as the study analysed them. | 0.273 to 2.41 |
| Diseases analysed with MTAG, stored as log odds | 11 | Labelled per SD instead of log odds, and as MTAG. No number changes. | 1 |
| Other MTAG studies | 47 | Labelled as MTAG. No number changes. | 1 |

The evidence for each study is in [the table](relabel-ogs-00011.tsv).

The new labels are `effect_type`, `effect_exposure`, `effect_exposure_unit`, `effect_unit` and `effect_derivation` ([ADR 0047](../../../docs/adr/0047-effects-carry-a-scale-a-type-and-a-derivation.md)). Blank means not recorded.

## How sure the new scales are
- An SD from a matching study is an estimate. If it is 10% too large, every converted effect is 10% too small.
- The lipid SDs pool the two European cohorts that report HDL and triglycerides on the log scale, and the 12 whose LDL SD is at least 30 mg/dL; smaller LDL SDs in the paper's table were left out as implausible.

## What to do with old results
Anything computed from the beta or SE of the 130 rescaled studies should be recomputed. An old effect can be converted: new effect = old effect × factor, and the same for SE. Each factor is in the Store's `manifest.json` (`provenance.effect_rescale`) and in the Validation Record. An interaction's effect is the change in the allele's effect with the exposure, not the allele's effect on the trait.

## What does not change
Z-scores, P-values, allele frequencies, sample sizes, the variants held and which are Top Hits. No study is removed.

## Still to be corrected
- GCST005327 (neuroticism): per SD of genotype, not per allele.
- GCST90624702 and GCST90624703: their labels, waist-hip ratio and weight, look swapped.
- GCST90029030 (hair colour): its recorded sample size is wrong.

## The 197 studies
- **Interactions whose authors standardised the trait:** GCST90014239, GCST90014240, GCST90014241, GCST90014242, GCST90274746, GCST90335174, GCST90335175, GCST90335176, GCST90501670, GCST90501671, GCST90501672, GCST90565570, GCST90565571, GCST90565572, GCST90565573, GCST90565574, GCST90565575, GCST90565576, GCST90565577, GCST90565578, GCST90565579, GCST90565580, GCST90565581, GCST90565582, GCST90565583, GCST90652549, GCST90399837, GCST90399838
- **Child brain volumes by early life stress:** GCST90255779, GCST90255780, GCST90255788, GCST90255789, GCST90255790, GCST90255791, GCST90255792, GCST90255793, GCST90255794, GCST90255795, GCST90255796, GCST90255797, GCST90255798, GCST90255799, GCST90255800, GCST90255801, GCST90296637, GCST90296638, GCST90296640, GCST90296641, GCST90296643, GCST90296644, GCST90296646, GCST90296647, GCST90296649, GCST90296650, GCST90296652, GCST90296653, GCST90296655, GCST90296656, GCST90296658, GCST90296659
- **Blood pressure, CRP and body fat interactions:** GCST90432181, GCST90566441, GCST90566442, GCST90624167, GCST90624168, GCST90624169, GCST90624170, GCST90624171, GCST90624172, GCST90809389, GCST90809390, GCST90809391, GCST90809395, GCST90809396, GCST90809397, GCST90809413, GCST90809414, GCST90809415, GCST90809425, GCST90809426, GCST90809427
- **Lipid interactions:** GCST90570666, GCST90570668, GCST90570670, GCST90570672, GCST90570674, GCST90570676, GCST90570678, GCST90570680, GCST90570682, GCST90570696, GCST90570698, GCST90570700, GCST90570702, GCST90570704, GCST90570706, GCST90570708, GCST90570710, GCST90570712
- **Interactions whose trait SD is not published:** GCST90274734, GCST90274735, GCST90274736, GCST90274737, GCST90274738, GCST90274739, GCST90274740, GCST90274741, GCST90274742, GCST90274743, GCST90274744, GCST90274745, GCST90274747, GCST90274748, GCST90274749, GCST90274750, GCST90274751, GCST90274752, GCST90566440, GCST90020165, GCST90020167
- **Disease and survival interactions:** GCST009238, GCST90016586, GCST90016587, GCST90016591, GCST90016592, GCST90020035
- **Yes or no traits, ordered categories and survival:** GCST007406, GCST90012105, GCST90104341, GCST90104343, GCST90104345, GCST90503075, GCST90503076, GCST90566695, ieu-a-1163, ieu-a-1164, ieu-a-1165, ieu-b-4859, ieu-b-4860
- **Diseases analysed with MTAG, stored as log odds:** GCST90449054, GCST90449063, GCST90668014, GCST90668015, GCST90449053, GCST90449055, GCST90449058, GCST90449060, GCST90449062, GCST90668013, GCST90668016
- **Other MTAG studies:** GCST90134592, GCST90134593, GCST90134594, GCST90134595, GCST90137411, GCST90137412, GCST90179146, GCST90179147, GCST90179148, GCST90179149, GCST90179150, GCST90179151, GCST90267362, GCST90267364, GCST90308719, GCST90319473, GCST90319474, GCST90319475, GCST90319476, GCST90319477, GCST90319478, GCST90319479, GCST90319480, GCST90319482, GCST90319483, GCST90319484, GCST90319485, GCST90319486, GCST90449057, GCST90449061, GCST90566700, GCST90566703, GCST90566706, GCST90570047, GCST90570048, GCST90651071, GCST90651072, GCST90651073, GCST90728570, GCST90824080, GCST90824081, GCST90824082, GCST90824083, GCST90319481, GCST90449056, GCST009722, GCST90012115
