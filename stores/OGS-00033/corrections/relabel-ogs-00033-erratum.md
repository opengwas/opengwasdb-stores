# Release Erratum: OGS-00033, effect scales and labels corrected for 20 studies (#643)

Not published yet. This line is replaced by the release and its date when it is.

## What was wrong
A build divides a study's effects by the trait's standard deviation (SD), which it estimates from the study's standard errors (SEs). That estimate assumes an ordinary effect of one allele. For an interaction, the SE also depends on how common the exposure is, so the estimate is not the trait's SD and the stored effects were in no usual unit. The Store also did not say which effects are interactions.

The correction multiplies beta and SE by one factor in 20 studies. The factors run from 0.918 to 9.71. Z-scores and P-values do not change.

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
Anything computed from the beta or SE of the 20 rescaled studies should be recomputed. An old effect can be converted: new effect = old effect × factor, and the same for SE. Each factor is in the Store's `manifest.json` (`provenance.effect_rescale`) and in the Validation Record. An interaction's effect is the change in the allele's effect with the exposure, not the allele's effect on the trait.

## What does not change
Z-scores, P-values, allele frequencies, sample sizes, the variants held and which are Top Hits. No study is removed.

## The 20 studies
- **Blood pressure, CRP and body fat interactions:** GCST90809371, GCST90809372, GCST90809373, GCST90809383, GCST90809384, GCST90809385, GCST90809410, GCST90809411, GCST90809412, GCST90809416, GCST90809417, GCST90809418
- **Lipid interactions:** GCST90570645, GCST90570647, GCST90570649, GCST90570651, GCST90570653, GCST90570655, GCST90570657
- **Interactions whose trait SD is not published:** GCST90269923
