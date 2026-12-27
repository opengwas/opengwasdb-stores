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
| `showcase-fields.tsv` | for each of the 668 traits without cases, its UK Biobank Showcase field: title, value type, unit, encoding and codes |

`manifest_generation.providers.ukb_b.build_rescale_table` writes the three tables from the review's evidence and the Showcase's public schema files.


## The binary traits: `linear_0_1`

BOLT-LMM fitted a linear model to each 0/1 outcome, so the effects are on the absolute risk scale. Each one's implied SD is `sqrt(k(1-k))` within 9%, and within 5% for all but four. `k` is the proportion of cases. The engine converts the effect to log odds, times `1/(k(1-k))`, and measures the implied SD from the Analysis's own cells first. It refuses a trait whose implied SD is not within 15% of `sqrt(k(1-k))`. The counts are blank where the release already holds them, and otherwise equal to them.

## The ordered and count traits: `divide_sd`

Which traits are ordered comes from the field types, never from the numbers. OpenGWAS's metadata gives the category PHESANT assigned each field: `Categorical Ordered`, `Continuous` or binary. That category is the input. `showcase-fields.tsv` adds the Showcase's own value type: of the 397, 299 are Categorical single, 96 Integer and 2 Continuous. Two Continuous fields, ukb-b-5359 (alcohol, g) and ukb-b-10414 (length of major roads within 100 m, metres), are Categorical Ordered in PHESANT, which treats a field with few distinct values as ordered. So they were analysed on their own values, not rank-normalised.

The engine measures each trait's SD from its own SEs and divides by it. The result is **per SD, estimated from the study's SEs**, of the trait in the unit `source_unit` names. It is not per SD of the trait as UK Biobank measured it. The row then records that SD as `original_sd`, with `original_sd_method` `estimated_from_source_maf`. The catalogue shows those cells, and the erratum must use those words.

`source_unit` is the unit UK Biobank's public Showcase gives the field, taken from schema 1 (data fields) and schema 5 (integer encodings), downloaded on 27 December 2026. Of each encoding, only codes of 0 or more are listed. The negative codes ("Do not know", "Prefer not to answer", "None of the above", "Do not drink hot drinks") are answers PHESANT treats as missing.

- **Integer and Continuous fields:** the Showcase unit, with `/` written as "per": "days per week", "cups per day", "years". An Integer field with no unit whose title counts something ("Number of …", "Lifetime number of …", "Reported occurrences of …") is a "count".
- **Oxford WebQ intake fields** (encodings 100001–100007, 100016 and 100017): "number of <Showcase unit>, as category codes (half, 1, 2, 3+)".
- **Other categorical fields:** "ordered category code (…)", with every code and its meaning. PHESANT may have reordered or merged codes. The text gives the Showcase coding, not PHESANT's.
- **Unit not established**, given as "ordered category code": 12 Integer fields with no Showcase unit and no count in the title. They are ukb-b-622 and ukb-b-14449 (index of best refractometry result, right and left), ukb-b-953 (values wanted), ukb-b-4630 (neuroticism score), ukb-b-7593 (ECG phase duration), ukb-b-15268 (ECG, number of stages in a phase), ukb-b-7596, ukb-b-11866, ukb-b-15924 and ukb-b-16112 (keratometry indices), ukb-b-15122 (maximum digits remembered correctly) and ukb-b-16872 (round of numeric memory test).

No individual-level UK Biobank data was read.

## The traits left as they are

- **256 continuous traits.** PHESANT rank-normalised them before BOLT-LMM, so SD units are right. 102 of them are Showcase Integer fields with enough distinct values for PHESANT to treat them as continuous. 79 imply an SD of 0.59–0.95 under BOLT-LMM, which `divide_sd`'s 5% guard would accept. They must stay out of any table.
- **14 ordered traits whose implied SD is within 5% of 1.** `divide_sd` refuses them, because dividing would move the SE by under 5%. Their effect per code is within 5% of per SD.
- **ukb-b-3291 (standard tea intake).** Its implied SD is 165.7, but the spread of its estimate is 0.5539. That is past the build's absolute bound of 0.5, though only 0.3% of the SD, so `divide_sd` refuses it. It stays mislabelled, and the erratum must name it.

## Checks

- `opengwasdb rescale-effects /data/opengwasdb/stores-0.4.0/OGS-00009/store.opengwasdb rescale-ogs-00009.tsv --plan --n-workers 32`, with opengwasdb 0.47.0, accepted all 2,243 rows of the registered release (`OGS-00009-completed`, format 0.4.0). It took 20.2 s, with 1.27 GB peak RSS.
  - Binary factors run from 4.0 to 21,046, median 146.
  - Ordered factors run from 0.0116 to 19.0, median 1.51.
- A `--plan` of the 15 ordered traits left out refused each one for the reason above.
- To rebuild the tables: `python3 -m manifest_generation.providers.ukb_b.build_rescale_table --evidence /data/opengwasdb/work/orchestrate/opengwasdb-stores-643/tmp/O1 [--showcase <dir with schema1.tsv and schema5.tsv>]`. Without `--showcase`, it reads `showcase-fields.tsv`.
  - The evidence directory holds `rescale-ogs-00009-DRAFT.tsv`, `ukbb-quantitative.tsv` and `ukbb-ordered-list.tsv`.
  - The Showcase files downloaded had sha256 `2d7b5f39…` (schema 1) and `19d1a4d6…` (schema 5).
