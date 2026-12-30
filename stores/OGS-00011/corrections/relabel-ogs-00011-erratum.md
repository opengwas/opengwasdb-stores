# Release Erratum: OGS-00011, effect scales and labels corrected for 197 studies (#643)

Not published yet. This line is replaced by the release and its date when it is.

## What was wrong
A build divides a study's effects by the trait's standard deviation (SD), which it estimates from the study's standard errors (SEs). That estimate assumes an ordinary effect of one allele. For an interaction, the SE also depends on how common the exposure is, so the estimate is not the trait's SD and the stored effects were in no usual unit. Some other studies were stored on the wrong scale, such as a yes or no trait stored per SD. The Store also did not say which effects are interactions or come from MTAG.

The release was built again from the source files with each study on its corrected scale, together with a repair of A/T and C/G variants that is described separately. The scale correction alone multiplies beta and SE by one factor in each of 130 studies. The factors run from 0.0117 to 5.46. The other 67 change only in their labels. Z-scores and P-values do not change for it.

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
Anything computed from the beta or SE of the 130 rescaled studies should be recomputed. An old effect can be converted: new effect = old effect × factor, and the same for SE. The factors are listed below. At a variant that the A/T and C/G repair changed, take the new release's value instead of converting. An interaction's effect is the change in the allele's effect with the exposure, not the allele's effect on the trait.

## What the scale correction does not change
Z-scores, P-values, allele frequencies, sample sizes, the variants held and which are Top Hits. No study is removed. The A/T and C/G repair changes some of these at the variants it covers.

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

## Factors

A study not listed here changed only in its labels.

| Study | New effect = old effect × |
|---|---:|
| GCST007406 | 1.88902 |
| GCST90012105 | 0.272815 |
| GCST90014239 | 1.99336 |
| GCST90014240 | 1.93916 |
| GCST90014241 | 1.94588 |
| GCST90014242 | 1.93377 |
| GCST90020165 | 0.144751 |
| GCST90020167 | 0.868739 |
| GCST90104341 | 2.25641 |
| GCST90104343 | 2.27404 |
| GCST90104345 | 2.413 |
| GCST90255779 | 0.822395 |
| GCST90255780 | 0.876364 |
| GCST90255788 | 0.875815 |
| GCST90255789 | 0.784661 |
| GCST90255790 | 0.784645 |
| GCST90255791 | 0.822243 |
| GCST90255792 | 0.847089 |
| GCST90255793 | 0.651986 |
| GCST90255794 | 0.815556 |
| GCST90255795 | 0.82469 |
| GCST90255796 | 0.786493 |
| GCST90255797 | 0.786406 |
| GCST90255798 | 0.824122 |
| GCST90255799 | 0.849953 |
| GCST90255800 | 0.653569 |
| GCST90255801 | 0.815127 |
| GCST90274734 | 2.30961 |
| GCST90274735 | 1.98818 |
| GCST90274736 | 1.88995 |
| GCST90274737 | 2.02538 |
| GCST90274738 | 2.13119 |
| GCST90274739 | 2.44667 |
| GCST90274740 | 1.51098 |
| GCST90274741 | 1.88078 |
| GCST90274742 | 1.82235 |
| GCST90274743 | 1.07547 |
| GCST90274744 | 2.00935 |
| GCST90274745 | 2.09538 |
| GCST90274746 | 1.64947 |
| GCST90274747 | 1.69375 |
| GCST90274748 | 2.35276 |
| GCST90274749 | 3.7545 |
| GCST90274750 | 1.55075 |
| GCST90274751 | 1.37295 |
| GCST90274752 | 2.31973 |
| GCST90296637 | 0.777009 |
| GCST90296638 | 0.776137 |
| GCST90296640 | 0.70446 |
| GCST90296641 | 0.70469 |
| GCST90296643 | 0.741122 |
| GCST90296644 | 0.74179 |
| GCST90296646 | 0.70664 |
| GCST90296647 | 0.706872 |
| GCST90296649 | 0.750879 |
| GCST90296650 | 0.748167 |
| GCST90296652 | 0.724036 |
| GCST90296653 | 0.724369 |
| GCST90296655 | 0.76529 |
| GCST90296656 | 0.765496 |
| GCST90296658 | 0.599633 |
| GCST90296659 | 0.599792 |
| GCST90335174 | 1.99332 |
| GCST90335175 | 1.9886 |
| GCST90335176 | 2.00365 |
| GCST90399837 | 0.973743 |
| GCST90399838 | 0.946448 |
| GCST90432181 | 1.99626 |
| GCST90501670 | 2.09696 |
| GCST90501671 | 2.08077 |
| GCST90501672 | 2.09906 |
| GCST90503075 | 2.12762 |
| GCST90503076 | 1.98057 |
| GCST90565570 | 1.98008 |
| GCST90565571 | 2.03915 |
| GCST90565572 | 2.10866 |
| GCST90565573 | 2.08991 |
| GCST90565574 | 1.99108 |
| GCST90565575 | 1.99375 |
| GCST90565576 | 2.07708 |
| GCST90565577 | 2.05709 |
| GCST90565578 | 2.05649 |
| GCST90565579 | 2.12055 |
| GCST90565580 | 2.10224 |
| GCST90565581 | 2.0698 |
| GCST90565582 | 2.08993 |
| GCST90565583 | 2.00005 |
| GCST90566440 | 2.5395 |
| GCST90566441 | 1.3222 |
| GCST90566442 | 0.568068 |
| GCST90566695 | 0.436173 |
| GCST90570666 | 3.21987 |
| GCST90570668 | 2.41112 |
| GCST90570670 | 3.45174 |
| GCST90570672 | 5.31164 |
| GCST90570674 | 3.80509 |
| GCST90570676 | 4.20013 |
| GCST90570678 | 4.8436 |
| GCST90570680 | 3.2226 |
| GCST90570682 | 4.61973 |
| GCST90570696 | 3.52868 |
| GCST90570698 | 3.72129 |
| GCST90570700 | 3.78164 |
| GCST90570702 | 5.45871 |
| GCST90570704 | 4.85119 |
| GCST90570706 | 4.3455 |
| GCST90570708 | 5.39631 |
| GCST90570710 | 5.2818 |
| GCST90570712 | 4.56982 |
| GCST90624167 | 1.57974 |
| GCST90624168 | 1.55774 |
| GCST90624169 | 1.51543 |
| GCST90624170 | 1.49151 |
| GCST90624171 | 1.56301 |
| GCST90624172 | 1.53159 |
| GCST90652549 | 0.0117368 |
| GCST90809389 | 2.72814 |
| GCST90809390 | 2.74562 |
| GCST90809391 | 2.87462 |
| GCST90809395 | 3.16959 |
| GCST90809396 | 3.13822 |
| GCST90809397 | 3.3346 |
| GCST90809413 | 1.35102 |
| GCST90809414 | 1.32409 |
| GCST90809415 | 1.37399 |
| GCST90809425 | 0.9331 |
| GCST90809426 | 0.949029 |
| GCST90809427 | 0.963897 |
| ieu-b-4859 | 0.451137 |
| ieu-b-4860 | 0.449612 |
