# Effect-scale review of OGS-00009 (UK Biobank, `ukb-b`)

All 2,514 Analyses in OGS-00009 are labelled SD units (`stored_effect_scale` `sd`, `original_sd_method` `declared_standardised`), because their GWAS-VCFs say `units: SD`. Only the continuous ones are (#643). On 27 December 2026 the owner, Gibran Hemani (`explodecomputer`), decided on #643:

- the 1,846 binary traits are converted to log odds in place, from the published counts;
- the 397 ordered-category and count traits are divided by an SD estimated from their own standard errors, in the same release;
- the 256 continuous traits are untouched.

Publishing the corrected release needs separate approval.

| File | What |
|---|---|
| `rescale-ogs-00009.tsv` | the 2,243 Analyses for `opengwasdb rescale-effects`, in the format it reads: 1,846 `linear_0_1` and 397 `divide_sd` |
| `unchanged-ogs-00009.tsv` | the 271 Analyses left as they are, each with its reason: 256 continuous and 15 ordered. `implied_sd_from_vcf` is the review's estimate from each GWAS-VCF's first 20,000 usable rows, within −0.3% to +0.9% of the engine's |
| `recoded-ogs-00009.tsv` | the 228 divided traits whose codes PHESANT changed before the model: Showcase codes, PHESANT's rule and the unit as modelled |
| `traits-ogs-00009.tsv` | evidence: each of the 2,514 Analyses, with its PHESANT category, Showcase field, counts, the review's implied SD and what `--plan` made of it (`plan`) |
| `showcase-fields.tsv` | evidence: for each of the 668 traits without cases, its UK Biobank Showcase field: title, value type, unit, encoding and codes |
| `phesant-data-coding-ordinal-info.csv` | evidence: PHESANT's rules for those fields' encodings, the rows of [`variable-info/data-coding-ordinal-info.txt`](https://github.com/MRCIEU/PHESANT/blob/bac7955d63c4a97b6c37cc4e9c0353c9dceeb4b6/variable-info/data-coding-ordinal-info.txt) at MRCIEU/PHESANT `bac7955d` (10 June 2018, MIT licence) |

`manifest_generation.providers.ukb_b.build_rescale_table` writes the three tables from the evidence files here alone. Before writing anything, it checks that `traits-ogs-00009.tsv` holds the registered Store's 2,514 Analyses (`stores/OGS-00009/analyses.tsv`), each once, with the reviewed plans.


## The binary traits: `linear_0_1`

BOLT-LMM fitted a linear model to each 0/1 outcome, so the effects are on the absolute risk scale. Each one's implied SD is `sqrt(k(1-k))` within 9%, and within 5% for all but four. `k` is the proportion of cases. The engine converts the effect to log odds, times `1/(k(1-k))`, and measures the implied SD from the Analysis's own cells first. It refuses a trait whose implied SD is not within 15% of `sqrt(k(1-k))`. The counts are blank where the release already holds them, and otherwise equal to them.

## The ordered and count traits: `divide_sd`

Which traits are ordered comes from the field types, never from the numbers. OpenGWAS's metadata gives the category PHESANT assigned each field: `Categorical Ordered`, `Continuous` or binary. That category is the input. `showcase-fields.tsv` adds the Showcase's own value type: of the 397, 299 are Categorical single, 96 Integer and 2 Continuous. Two Continuous fields, ukb-b-5359 (alcohol, g) and ukb-b-10414 (length of major roads within 100 m, metres), are Categorical Ordered in PHESANT, which treats a field with few distinct values as ordered. So they were analysed on their own values, not rank-normalised.

The engine measures each trait's SD from its own SEs and divides by it. The result is **per SD, estimated from the study's SEs**, of the trait in the unit `source_unit` names. It is not per SD of the trait as UK Biobank measured it. The row then records that SD as `original_sd`, with `original_sd_method` `estimated_from_source_maf`. The catalogue shows those cells, and the erratum must use those words.

`source_unit` is the unit UK Biobank's public Showcase gives the field, taken from schema 1 (data fields) and schema 5 (integer encodings), downloaded on 27 December 2026. Of each encoding, only codes of 0 or more are kept. The negative codes ("Do not know", "Prefer not to answer", "None of the above", "Do not drink hot drinks") are answers PHESANT treats as missing. An Integer field's PHESANT rule only drops answers (`-10=NA`, `0=NA`), so its unit stands.

- **Integer and Continuous fields:** the Showcase unit, with `/` written as "per": "days per week", "cups per day", "years". An Integer field with no unit whose title counts something ("Number of …", "Lifetime number of …", "Reported occurrences of …") is a "count".
- **Categorical fields:** "ordered category code (…)", with every code the model saw and its meaning, in the order of the codes. PHESANT recodes some answers before the model (`WAS/testCatSingle.r` at `bac7955d`), and then the codes are given **as modelled**, as "ordered category code as modelled (…)". PHESANT's rules, applied in this order:
  1. `reassignments`: `a=b` makes answer `a` code `b`, so two answers can share a code ("6 Never or almost never or No friends/family outside household"); `a=NA`, or a code below 0, drops it.
  2. `ordering`: the listed codes become 1 to N in that order, and any other answer is dropped. Facial ageing's Showcase codes are 1 younger, 2 older, 3 about your age; PHESANT orders `1|3|2`, so the model saw 1 younger, 2 about your age, 3 older.
  3. `default_value`: a respondent of the 24-hour dietary questionnaire (field 20082) with no answer is given 0, "none".
- **Oxford WebQ intake fields** (encodings 100001–100007, 100016 and 100017): "number of <Showcase unit>, as ordered category code as modelled (0 none, 1 half, 2 1, …)". Encoding 100007 has no `ordering`, so its "6+" stays code 600, as PHESANT left it.
- **Unit not established**, given as "ordered category code" with no list: a categorical field whose PHESANT rule names a code the Showcase does not give, reassigns an answer below 0 to a kept code, or gives a default for another field; and one with no PHESANT rule. None of the 397 is such a field.
- **Integer fields with no unit**, also given as "ordered category code": 12 Integer fields with no Showcase unit and no count in the title. They are ukb-b-622 and ukb-b-14449 (index of best refractometry result, right and left), ukb-b-953 (values wanted), ukb-b-4630 (neuroticism score), ukb-b-7593 (ECG phase duration), ukb-b-15268 (ECG, number of stages in a phase), ukb-b-7596, ukb-b-11866, ukb-b-15924 and ukb-b-16112 (keratometry indices), ukb-b-15122 (maximum digits remembered correctly) and ukb-b-16872 (round of numeric memory test).

No individual-level UK Biobank data was read.

### The 228 traits whose labels changed

These labels gave the Showcase coding until fix round 1 of #643, and now give the codes as modelled.

| Encoding | PHESANT's rule | Analyses |
|---|---|---|
| 18 | `ordering=1|2|0` | 1: ukb-b-4282 |
| 27 | `ordering=0|2|1` | 2: ukb-b-3499, ukb-b-8221 |
| 100001 | `ordering=555|1|200; default_value=0; default_related_field=20082` | 15: ukb-b-29, ukb-b-758, ukb-b-2375, ukb-b-2512, ukb-b-4150, ukb-b-5186, ukb-b-5213, ukb-b-8765, ukb-b-8917, ukb-b-10640, ukb-b-11004, ukb-b-12912, ukb-b-14690, ukb-b-19498, ukb-b-20023 |
| 100002 | `ordering=555|1|2|300; default_value=0; default_related_field=20082` | 6: ukb-b-243, ukb-b-1338, ukb-b-3143, ukb-b-5867, ukb-b-8442, ukb-b-11697 |
| 100003 | `ordering=555|1|2|300; default_value=0; default_related_field=20082` | 35: ukb-b-998, ukb-b-1099, ukb-b-1503, ukb-b-1814, ukb-b-3433, ukb-b-3542, ukb-b-4075, ukb-b-4088, ukb-b-4548, ukb-b-4740, ukb-b-5232, ukb-b-5382, ukb-b-6185, ukb-b-6214, ukb-b-7429, ukb-b-8007, ukb-b-8266, ukb-b-9857, ukb-b-11272, ukb-b-12067, ukb-b-12217, ukb-b-12602, ukb-b-13516, ukb-b-14171, ukb-b-14505, ukb-b-15555, ukb-b-15960, ukb-b-17189, ukb-b-17441, ukb-b-17775, ukb-b-18079, ukb-b-18718, ukb-b-19847, ukb-b-20122, ukb-b-20554 |
| 100004 | `ordering=555|1|2|3|400; default_value=0; default_related_field=20082` | 45: ukb-b-143, ukb-b-282, ukb-b-447, ukb-b-1164, ukb-b-1252, ukb-b-1255, ukb-b-2024, ukb-b-2035, ukb-b-2221, ukb-b-2237, ukb-b-3022, ukb-b-3383, ukb-b-3852, ukb-b-4007, ukb-b-4070, ukb-b-5362, ukb-b-5427, ukb-b-5522, ukb-b-5605, ukb-b-5627, ukb-b-5753, ukb-b-6154, ukb-b-6218, ukb-b-6500, ukb-b-7641, ukb-b-8676, ukb-b-8887, ukb-b-10546, ukb-b-10793, ukb-b-11563, ukb-b-12051, ukb-b-12658, ukb-b-13520, ukb-b-14166, ukb-b-14182, ukb-b-14746, ukb-b-15094, ukb-b-15321, ukb-b-16150, ukb-b-18659, ukb-b-18758, ukb-b-18956, ukb-b-19069, ukb-b-19862, ukb-b-19931 |
| 100005 | `ordering=444|555|1|2|3|4|500; default_value=0; default_related_field=20082` | 11: ukb-b-117, ukb-b-139, ukb-b-1160, ukb-b-3646, ukb-b-4569, ukb-b-5068, ukb-b-9835, ukb-b-9886, ukb-b-10217, ukb-b-16139, ukb-b-18788 |
| 100006 | `ordering=555|1|2|3|4|5|600; default_value=0; default_related_field=20082` | 42: ukb-b-311, ukb-b-337, ukb-b-602, ukb-b-748, ukb-b-930, ukb-b-1310, ukb-b-1780, ukb-b-1795, ukb-b-2183, ukb-b-2763, ukb-b-2832, ukb-b-2966, ukb-b-3000, ukb-b-3193, ukb-b-3713, ukb-b-3751, ukb-b-3975, ukb-b-4566, ukb-b-4955, ukb-b-4961, ukb-b-4964, ukb-b-5064, ukb-b-5277, ukb-b-6246, ukb-b-6298, ukb-b-7030, ukb-b-8374, ukb-b-8759, ukb-b-8793, ukb-b-9524, ukb-b-12670, ukb-b-12763, ukb-b-12901, ukb-b-13281, ukb-b-13556, ukb-b-13616, ukb-b-14351, ukb-b-15564, ukb-b-16124, ukb-b-16449, ukb-b-19142, ukb-b-19806 |
| 100007 | `default_value=0; default_related_field=20082` | 2: ukb-b-4078, ukb-b-13344 |
| 100009 | `ordering=111|1; default_value=0; default_related_field=20082` | 6: ukb-b-1004, ukb-b-4580, ukb-b-5332, ukb-b-8553, ukb-b-11491, ukb-b-12558 |
| 100011 | `ordering=0|10|1030|3060|12|24|46|600` | 2: ukb-b-2115, ukb-b-13702 |
| 100016 | `ordering=555|1|2|3|4|500; default_value=0; default_related_field=20082` | 10: ukb-b-39, ukb-b-530, ukb-b-770, ukb-b-4414, ukb-b-4442, ukb-b-5185, ukb-b-5847, ukb-b-6373, ukb-b-10829, ukb-b-16010 |
| 100017 | `ordering=444|555|1|2|300; default_value=0; default_related_field=20082` | 34: ukb-b-588, ukb-b-621, ukb-b-730, ukb-b-812, ukb-b-905, ukb-b-1604, ukb-b-2299, ukb-b-2468, ukb-b-2530, ukb-b-2691, ukb-b-2867, ukb-b-2975, ukb-b-3055, ukb-b-4043, ukb-b-4058, ukb-b-5008, ukb-b-6181, ukb-b-7420, ukb-b-9686, ukb-b-10565, ukb-b-10932, ukb-b-11880, ukb-b-12236, ukb-b-12836, ukb-b-13567, ukb-b-14145, ukb-b-15212, ukb-b-15710, ukb-b-15945, ukb-b-16077, ukb-b-16710, ukb-b-17223, ukb-b-18007, ukb-b-20341 |
| 100267 | `ordering=0|2|1` | 7: ukb-b-5764, ukb-b-12205, ukb-b-14149, ukb-b-17553, ukb-b-18176, ukb-b-18389, ukb-b-19206 |
| 100327 | `reassignments=7=6` | 1: ukb-b-5379 |
| 100334 | `reassignments=5=-4` | 1: ukb-b-4549 |
| 100338 | `ordering=1|0|2` | 1: ukb-b-11768 |
| 100347 | `ordering=0|2|1` | 1: ukb-b-223 |
| 100428 | `ordering=1|3|2` | 1: ukb-b-4650 |
| 100435 | `ordering=1|3|2` | 1: ukb-b-2148 |
| 100479 | `reassignments=7=-4` | 1: ukb-b-2105 |
| 100536 | `reassignments=5=-2` | 1: ukb-b-7422 |
| 100540 | `ordering=3|0|2` | 1: ukb-b-2094 |
| 100637 | `ordering=0|13|12|11` | 1: ukb-b-5436 |

### Checked against known effects

Each label's order was read against a variant whose direction is known, at the live Store with `ogquery lookup`:

| Trait | Variant | z | Label's direction |
|---|---|---:|---|
| ukb-b-2148 facial ageing (as modelled) | MC1R rs1805007-T, the red-hair allele, looks older | +8.9 | toward 3, older |
| ukb-b-4650 comparative body size at age 10 (as modelled) | FTO rs1421085-C, raises BMI | +33.3 | toward 3, plumper |
| ukb-b-311 white wine intake (as modelled) | ADH1B rs1229984-C, the common allele, drinks more | +4.8 | toward more glasses |
| ukb-b-19560 skin colour (Showcase order) | MC1R rs1805007-T, fairer skin | −116 | toward 1, very fair |
| ukb-b-4711 usual walking pace (Showcase order) | FTO rs1421085-C | −7.6 | toward 1, slow |

Under the Showcase coding, the first two would read the wrong way: z +8.9 toward "about your age", +33.3 toward "about average".

## The traits left as they are

- **256 continuous traits.** PHESANT rank-normalised them before BOLT-LMM, so SD units are right. 102 of them are Showcase Integer fields with enough distinct values for PHESANT to treat them as continuous. 79 imply an SD of 0.59–0.95 under BOLT-LMM, which `divide_sd`'s 5% guard would accept. They must stay out of any table.
- **14 ordered traits whose implied SD is within 5% of 1.** `divide_sd` refuses them, because dividing would move the SE by under 5%. Their effect per code is within 5% of per SD.
- **ukb-b-3291 (standard tea intake).** Its implied SD is 165.7, but the spread of its estimate is 0.5539. That is past the build's absolute bound of 0.5, though only 0.3% of the SD, so `divide_sd` refuses it. It stays mislabelled, and the erratum must name it.

## Checks

- `opengwasdb rescale-effects /data/opengwasdb/stores-0.4.0/OGS-00009/store.opengwasdb rescale-ogs-00009.tsv --plan --n-workers 32`, with opengwasdb 0.47.0, accepted all 2,243 rows of the registered release (`OGS-00009-completed`, format 0.4.0). It took 20.2 s, with 1.27 GB peak RSS.
  - Binary factors run from 4.0 to 21,046, median 146.
  - Ordered factors run from 0.0116 to 19.0, median 1.51.
- A `--plan` of the 15 ordered traits left out refused each one for the reason above.
- To rebuild the tables: `python3 -m manifest_generation.providers.ukb_b.build_rescale_table [--showcase <dir with schema1.tsv and schema5.tsv>]`. Without `--showcase`, it reads `showcase-fields.tsv`.
  - `traits-ogs-00009.tsv` was made once from the review's files (`rescale-ogs-00009-DRAFT.tsv`, `ukbb-quantitative.tsv`, `ukbb-ordered-list.tsv`) and the `--plan` results above.
  - The Showcase files downloaded had sha256 `2d7b5f39…` (schema 1) and `19d1a4d6…` (schema 5).
