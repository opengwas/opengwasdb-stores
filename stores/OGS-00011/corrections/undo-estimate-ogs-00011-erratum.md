# Release Erratum: OGS-00011, an estimated standard deviation undone for 367 studies (#643)

Published on 30 December 2026 at 12:32 UTC as release OGS-00011-s-20261230T121759Z, replacing OGS-00011-s-20261229T223429Z (opengwasdb 0.53.0).

## What was wrong
OGS-00011 stores the effects of continuous traits per standard deviation (SD) of the trait. These 367 studies had already published their effects per SD. The build did not know that: it estimated an SD for each from the study's standard errors (SEs), allele frequencies and sample size, and divided the effects by it. So each study's effect sizes (beta) and SEs are too small or too large by one factor. The Z-scores and P-values are right.

The correction multiplies each study's beta and SE by the SD it was divided by, which returns them to the published values.

- The factors run from 0.424 to 2.403, with a median of 0.936.
- **257 studies' effects were too large**, so they are made smaller, and **110 were too small**.
- 149 change by more than 10%, and 15 by a factor of more than 1.5 either way.
- On a private copy, the corrected effects of all 367 agreed with the studies' published files at sampled variants.

### How we know they were per SD
- **297 studies**: the paper, its submitters' notes or its method says so.
- **70 studies**: no text settles it, so the numbers do. For example, the SD the build estimated fits no natural unit of the trait.
- **For 73 studies, the published SEs imply an SD more than 15% away from 1.** Each has a note. For 10 of them no reason has been found: GCST000760, GCST002783, GCST003766, GCST90295949, GCST90295950, GCST90295951, GCST90428429, ieu-b-5115, GCST90179148, GCST90179150. The evidence still says their effects are per SD.

The evidence for each study is in [the table](undo-estimate-ogs-00011.tsv), and in [a searchable page](../../../docs/ogs00011-367-corrections.html).

### Nine sample sizes are corrected too

| study | trait | sample size before | after |
|---|---|---:|---:|
| GCST90029008 | Height | 673,878 | 458,303 |
| GCST90029025 | Basal metabolic rate | 534,045 | 451,316 |
| GCST90590320 | Vertebrae bone marrow fat fraction | 37,589 | 22,778 |
| ieu-a-792 | Urate | 17,078 | 9,445 |
| ieu-a-793 | Urate | 10,058 | 4,613 |
| ieu-a-794 | Urate | 7,189 | 4,690 |
| ieu-a-795 | Urate | 9,445 | 17,078 |
| ieu-a-796 | Urate | 4,613 | 10,058 |
| ieu-a-797 | Urate | 4,690 | 7,189 |

For the six urate studies, the overweight and obese groups' sizes were the wrong way round in legacy OpenGWAS; the new ones are from Table 1 of the paper (PMID 25811787). For the other three, the recorded total is the whole study's, and every row of the file gives the smaller N.

## What to do with old results
Anything computed from the beta or SE of these 367 studies before this release should be recomputed: MR estimates, meta-analyses, effect comparisons and polygenic scores. Old effects can be converted: new effect = old effect × factor, and the same for SE. The factor is listed per study in the table (`sd_to_undo`), in the Store's `manifest.json` (`provenance.effect_rescale`) and in the Validation Record.

For the nine studies above, anything that used the sample size should be recomputed too, such as LD score regression.

GCST90239655 and GCST90590320 were also corrected on 29 December 2026 (#647). Their factors here apply to the effects as published that day.

## What does not change
- **For every study:** Z-scores, P-values, allele frequencies, the variants held, and which variants are Top Hits. Results that used only Z or P do not change: association signals, Top Hits, clumping, and colocalisation by P-value.
- **For the 367:** in `analyses.tsv`, `original_sd` and its dispersion become blank and `original_sd_method` becomes `declared_standardised`. For 14 (ieu-b-5146 to ieu-b-5159) `original_effect_scale` becomes `sd`. The nine sample sizes change. Nothing else in their rows does.
- **For the other 3,825 studies nothing stored changes.**

## Still to be corrected
These studies are known or suspected to be wrong in another way, and are left as they are here. They need the new labels of [ADR 0047](../../../docs/adr/0047-effects-carry-a-scale-a-type-and-a-derivation.md), or facts not yet found:

- GCST007406 (healthspan): stored per SD, but a log hazard ratio.
- GCST90503075 and GCST90503076 (plaque burden): stored per SD, but log odds.
- GCST90104341, GCST90104343 and GCST90104345 (physical activity): stored per SD, but log odds.
- GCST90012105 (oestradiol, detected or not) and GCST90566695 (university degree): yes/no traits analysed as 0/1.
- GCST90624702 and GCST90624703: their labels, waist-hip ratio and weight, look swapped.
- GCST005327 (neuroticism): per SD of genotype, not per allele.
- GCST90029030 (hair colour): its recorded sample size is wrong.
- The interaction studies, whose labels say so: their effects are not ordinary per-allele effects.

## The 367 studies
GCST000755, GCST000758, GCST000759, GCST000760, GCST002216, GCST002221, GCST002222, GCST002223, GCST002783, GCST003435, GCST003766, GCST003769, GCST003770, GCST006288, GCST006979, GCST007429, GCST007432, GCST008396, GCST011941, GCST011942, GCST011943, GCST012226, GCST012227, GCST012231, GCST90000025, GCST90000026, GCST90000027, GCST90000030, GCST90000045, GCST90000046, GCST90000047, GCST90000614, GCST90000615, GCST90000616, GCST90000617, GCST90002346, GCST90002390, GCST90002392, GCST90002393, GCST90002395, GCST90002397, GCST90002403, GCST90002412, GCST90012103, GCST90012104, GCST90012113, GCST90012114, GCST90012115, GCST90016666, GCST90016667, GCST90016668, GCST90016669, GCST90016670, GCST90016671, GCST90016672, GCST90020024, GCST90020025, GCST90020027, GCST90020028, GCST90020029, GCST90025945, GCST90025946, GCST90025947, GCST90025949, GCST90025950, GCST90025951, GCST90025952, GCST90025955, GCST90025956, GCST90025957, GCST90025958, GCST90025959, GCST90025960, GCST90025962, GCST90025963, GCST90025964, GCST90025965, GCST90025966, GCST90025968, GCST90025969, GCST90025970, GCST90025971, GCST90025972, GCST90025973, GCST90025974, GCST90025975, GCST90025976, GCST90025977, GCST90025978, GCST90025981, GCST90025982, GCST90025983, GCST90025984, GCST90025985, GCST90025987, GCST90025988, GCST90025989, GCST90025993, GCST90025994, GCST90025995, GCST90025997, GCST90025998, GCST90026372, GCST90026394, GCST90026395, GCST90026397, GCST90026401, GCST90026402, GCST90026407, GCST90029008, GCST90029025, GCST90061418, GCST90091050, GCST90093335, GCST90093342, GCST90093344, GCST90093345, GCST90093346, GCST90094400, GCST90094401, GCST90100572, GCST90100573, GCST90100574, GCST90100575, GCST90100578, GCST90100580, GCST90100582, GCST90104462, GCST90104463, GCST90104464, GCST90104465, GCST90104466, GCST90104467, GCST90104468, GCST90104469, GCST90104470, GCST90104471, GCST90104472, GCST90104596, GCST90129635, GCST90134594, GCST90134595, GCST90162564, GCST90179147, GCST90179148, GCST90179150, GCST90239649, GCST90239652, GCST90239655, GCST90239658, GCST90239661, GCST90239664, GCST90239667, GCST90239670, GCST90239673, GCST90239676, GCST90239821, GCST90239822, GCST90245992, GCST90255778, GCST90255781, GCST90255782, GCST90255783, GCST90255784, GCST90255785, GCST90255786, GCST90255787, GCST90267385, GCST90267386, GCST90267388, GCST90267389, GCST90267390, GCST90267391, GCST90267578, GCST90268462, GCST90268463, GCST90268464, GCST90268465, GCST90268466, GCST90268467, GCST90268468, GCST90268469, GCST90268470, GCST90268471, GCST90268472, GCST90268473, GCST90268474, GCST90268475, GCST90268476, GCST90268477, GCST90268478, GCST90268479, GCST90268480, GCST90268481, GCST90268482, GCST90268483, GCST90268484, GCST90268485, GCST90268486, GCST90268487, GCST90268488, GCST90268489, GCST90268490, GCST90268491, GCST90268492, GCST90268493, GCST90268494, GCST90268495, GCST90268496, GCST90268497, GCST90268498, GCST90268499, GCST90268500, GCST90270100, GCST90270102, GCST90275192, GCST90275193, GCST90275194, GCST90275195, GCST90275196, GCST90295949, GCST90295950, GCST90295951, GCST90296636, GCST90296639, GCST90296642, GCST90296645, GCST90296648, GCST90296651, GCST90296654, GCST90296657, GCST90302888, GCST90302889, GCST90302890, GCST90302891, GCST90302892, GCST90305767, GCST90428429, GCST90428446, GCST90428447, GCST90428448, GCST90429790, GCST90435150, GCST90451702, GCST90451737, GCST90455589, GCST90455590, GCST90455591, GCST90455592, GCST90455595, GCST90455596, GCST90455597, GCST90455598, GCST90455599, GCST90455600, GCST90483482, GCST90483487, GCST90502757, GCST90565838, GCST90565842, GCST90565843, GCST90565844, GCST90565845, GCST90570047, GCST90570048, GCST90590312, GCST90590313, GCST90590314, GCST90590315, GCST90590316, GCST90590320, GCST90590321, GCST90624699, GCST90652471, GCST90652472, GCST90652548, GCST90652551, GCST90652552, GCST90652553, GCST90652554, GCST90652555, GCST90652556, GCST90652557, GCST90652558, GCST90667997, GCST90667998, GCST90667999, GCST90668000, GCST90672032, GCST90672033, GCST90672034, GCST90672035, GCST90672036, GCST90672037, GCST90672038, GCST90672039, GCST90672040, GCST90704619, GCST90704622, GCST90711138, GCST90726625, GCST90728570, GCST90728584, GCST90728585, GCST90728586, GCST90728587, GCST90824080, GCST90833057, GCST90860793, GCST90860861, GCST90992813, GCST90994711, GCST90994712, GCST90994714, GCST90994715, GCST90994716, GCST90994717, GCST90994720, GCST90994721, GCST91006210, ieu-a-100, ieu-a-101, ieu-a-1018, ieu-a-102, ieu-a-103, ieu-a-1049, ieu-a-1050, ieu-a-1051, ieu-a-1052, ieu-a-1066, ieu-a-108, ieu-a-109, ieu-a-110, ieu-a-111, ieu-a-780, ieu-a-781, ieu-a-782, ieu-a-783, ieu-a-789, ieu-a-790, ieu-a-791, ieu-a-792, ieu-a-793, ieu-a-794, ieu-a-795, ieu-a-796, ieu-a-797, ieu-a-96, ieu-a-98, ieu-b-107, ieu-b-109, ieu-b-111, ieu-b-5115, ieu-b-5146, ieu-b-5147, ieu-b-5148, ieu-b-5149, ieu-b-5150, ieu-b-5151, ieu-b-5152, ieu-b-5153, ieu-b-5154, ieu-b-5155, ieu-b-5156, ieu-b-5157, ieu-b-5158, ieu-b-5159
