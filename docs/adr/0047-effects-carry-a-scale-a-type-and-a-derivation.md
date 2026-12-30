# Every effect carries a scale, a type and a derivation, and none is left out by default

## Status

**Accepted** by the owner, Gibran Hemani (`explodecomputer`), on 30 December 2026. That day they
agreed to three separate fields, to `log_or` without case counts, and to correcting the 367 studies
already per SD before the fields are built. They also ruled that no analysis leaves a study out by
default: it needs to be clear, not dropped.

The fields are implemented in opengwasdb (v0.54.0 to v0.56.0, its ADR 0128 and ADR 0122 decisions 35
to 38), in ogquery v0.25.0 and in this registry. The API and the R package still need them. The owner
accepted the table of studies to correct the same day. A check afterwards took out two studies that were
already right (GCST90267292, GCST90267293) and added five that an earlier erratum lists as wrong
(GCST007406, GCST90012105, GCST90104343, GCST90104345, GCST90566695). It is in each Store's bundle:
`stores/OGS-00011/corrections/relabel-ogs-00011.tsv` (197) and
`stores/OGS-00033/corrections/relabel-ogs-00033.tsv` (20). It supersedes the counts under "Studies
affected". It is not published yet.

Extends [ADR 0046](0046-shared-hybrids-take-analyses-from-several-source-collections.md) §10, on
correcting a wrong effect scale in place. Issues:
[#643](https://github.com/opengwas/opengwasdb-stores/issues/643),
[#647](https://github.com/opengwas/opengwasdb-stores/issues/647).

## Context

A Store labels each Analysis's beta `sd`, `log_or` or `log_hazard`. That is enough when beta is the
additive effect of one allele on a trait in SD units, or on a disease. It is not enough for:

- an interaction, whose beta is the change in effect with an exposure such as sex;
- a trait whose SD is not published, so its effects can only be in the source's own units;
- effects that come from MTAG or Genomic SEM rather than directly from a GWAS.

A single label such as "as reported" would mix three separate questions, and would not say what the
number means.

About 151 of the 39,796 Analyses in the Stores are not ordinary effects on a common scale.
Interactions were counted from study labels, so an unlabelled one would be missed. Beta already
spans two scales in any analysis across traits: about 28,700 Analyses are per SD and 11,100 are
log odds.

## Decision

1. **Common scale first.** An effect is stored per SD, as log odds or as log hazard wherever that
   can be done from published facts. Source units are the last resort.
2. **No guessed conversions.** An Analysis is converted only with a published SD or case count, or
   one measured from a matching study. How it was obtained is recorded.
3. **Labels, not exclusions.** MR, LD score regression, scores, PheWAS and lookups all return every
   Analysis. Effect type, scale and unit come back with each result, and users can filter on them.
   Interactions have their uses there, factorial MR among them.
4. **Unknown is allowed.** A missing case count or an unconfirmed effect type is stored as missing,
   never filled with a guess.
5. **Three fields answer three questions.** The scale field gains one value, and two are new.

   | Field | Question | Values |
   |---|---|---|
   | Effect scale (exists) | What unit is beta in? | `sd`, `log_or`, `log_hazard`, and new `source_units` with the unit written out, such as mmHg |
   | Effect type (new) | What does beta describe? | `additive`, `interaction`, `main_effect_in_interaction_model`; later `recessive` and `dominant` |
   | Derivation (new) | How was it produced? | `direct`, `mtag`, `genomic_sem` |

   - An interaction names its exposure, and the exposure's unit where the source gives one.
   - `log_or` no longer requires case counts. They can be marked missing.
   - Ratios, log-transformed traits, slopes and traits adjusted for BMI need no new field. They
     differ in the trait, so the trait label says so.
6. **A mixed request says so.** When a request mixes scales or effect types, the tool says so in a
   message and still returns everything.

## Studies affected

| Studies | Count | Store | Scale | What it needs |
|---|---:|---|---|---|
| Interactions, trait standardised in the paper | 4 | OGS-00011 | `sd` | Nothing more |
| Interactions, trait probably standardised | 20 | OGS-00011 | `sd` if confirmed | Check 2 papers |
| Blood pressure and lipid interaction studies | 36 | OGS-00011 | `sd` | The trait's SD |
| The same traits | 19 | OGS-00033 | `sd` | The trait's SD; 13 also have a joint-test P |
| Other quantitative interactions | 63 | OGS-00011 | `sd` or `source_units` | Read the papers |
| Sputum mucin interaction | 1 | OGS-00033 | `sd` or `source_units` | Read the paper; joint-test P |
| Disease and survival interaction studies | 6 | OGS-00011 | `log_or`, `log_hazard` | The new type only |
| Yes/no traits analysed as 0/1 | 2 | OGS-00011 | `source_units` | Case counts, to become `log_or` |

Eight of the OGS-00011 studies above are main effects from an interaction model: 6 blood pressure
and 2 COPD.

These ordinary studies stay on a common scale but need a new label or a check:

| Studies | Count | Change |
|---|---:|---|
| Plaque burden, ordered categories | 2 | `log_or`, case counts missing |
| Physical activity, yes/no | 3 | `log_or`, case counts missing |
| Breast cancer survival, ieu-a-1163 to ieu-a-1165 | 3 | `log_or` becomes `log_hazard` |
| Diseases analysed with MTAG | 13 | 11 look per SD, not log odds; check the papers |

## Reading the results

P and z can be compared across scales, because units cancel out. Beta can be compared only between
studies with the same scale and the same effect type.

| Analysis | What an interaction or source-unit study means there |
|---|---|
| PheWAS and lookups | P and z are valid. An interaction P says the effect differs by the exposure, not that the variant affects the trait |
| MR | The estimate is in the study's own unit. An interaction gives the change in effect with the exposure, as factorial MR needs |
| LD score regression | It uses z and N, so the unit doesn't matter. An interaction gives the heritability of the interaction, not of the trait |
| Scores | Weights from an interaction predict a difference in effect, not the trait |

The 14 joint-test studies in OGS-00033 are a special case. The Store's P comes from beta and SE, so
it isn't the published joint P. Their label says this.

## Considered options

- **One "as reported" label.** Rejected: it does not separate the unit from what is being
  estimated.
- **Leaving non-additive and source-unit effects out of MR, scores and LD score regression unless
  asked.** Proposed first, and rejected by the owner: they have valid uses, and a study that
  silently goes missing is harder to notice than one that is labelled.

## Consequences

- The work goes in this order:
  1. Correct the 367 OGS-00011 studies already per SD
     ([the table](../ogs00011-367-corrections.html)). It needs none of the new fields.
  2. Add the fields to the Store format, then to the query library, the API and the R package.
     Older engine versions will reject a Store that uses `source_units`.
  3. Read the papers for the studies marked above, and the 13 MTAG ones.
  4. Correct and relabel the studies in OGS-00011 and OGS-00033. The owner approves the final table
     before anything is published.
- GCST005327 (neuroticism) is per SD of genotype, not per allele. That is a fault in the data, to be
  corrected separately, and not a label.
