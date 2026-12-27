# Effect-scale review of OGS-00011 and its splice candidates

What the owner decided for each Analysis whose effects were in doubt (#643), and the evidence. The rules are ADR 0046 §8 to §11.

| File | What |
|---|---|
| `published.tsv` | 108 published Analyses, read against their papers and source files |
| `candidates.tsv` | 68 splice candidates, read the same way |
| `candidates-linear.tsv` | the 45 splice candidates converted from linear on 0/1, with the counts that set each factor |
| `rescale-ogs-00011.tsv` | the 224 Analyses approved for `opengwasdb rescale-effects`, in the format it reads |

In the first two, `verdict` is what the review proposed and `owner_decision` is what Gibran Hemani (`explodecomputer`) decided on 27 December 2026. Where they differ, the decision stands.

`owner_decision` is one of:

- `keep`, or `keep:erratum` where the evidence doesn't settle the scale: the Analysis stays as published and the Release Erratum lists it;
- `rescale:<basis>`: corrected in the Store by one factor;
- `rebuild:<repair>`: replaced in the splice, from a source repaired by `repair-source`;
- `remove`, or `remove_until_settled` where the Analysis is known to be wrong and its correction isn't;
- for candidates, `admit`, `admit:<repair>`, `leave_out` or `wait`.

A repair or factor was accepted only where the model, the units and the case fraction were each confirmed. The exceptions are the owner's: case counts estimated from the SE, in the rescale table, and the wider cohort's prevalence for three weighted traits.

`rescale-ogs-00011.tsv` leaves counts blank where the release already holds them. It is the 235 approved on 26 and 27 December, less the six of PMID 37069360, whose units aren't stated, and the six of PMID 39948438, which are rebuilt, plus GCST90012791.

Not covered here: the 49 published and 19 candidate Analyses whose effects are per standard deviation of genotype, and the rounded SEs. Their lists are on #643.

`candidates-linear.tsv` holds 35 candidates whose counts are published and whose SE is within 9% of what a linear model on 0/1 predicts, which ADR 0046 §9 converts, and 10 of PMID 37106081 that the owner approved with the cohort's prevalence. The conversion is first-order. It is roughest where cases are rarest: the smallest here has 168.
