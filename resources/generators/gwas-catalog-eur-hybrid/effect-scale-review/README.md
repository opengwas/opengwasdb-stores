# Effect-scale review of OGS-00011 and its splice candidates

What the owner decided for each Analysis whose effects were in doubt (#643), and the evidence. The rules are ADR 0046 §8 to §11.

| File | What |
|---|---|
| `published.tsv` | 108 published Analyses, read against their papers and source files |
| `candidates.tsv` | 68 splice candidates, read the same way |
| `genotype-sd.tsv` | 68 Analyses (49 published, 19 candidates) whose effects are per standard deviation of genotype |
| `candidates-linear.tsv` | the 45 splice candidates converted from linear on 0/1, with the counts that set each factor |
| `rescale-ogs-00011.tsv` | the 224 Analyses approved for `opengwasdb rescale-effects`, in the format it reads |
| `directions.tsv` | 49 published Analyses whose effects are for the wrong allele or for none, that copy one removed, or that hold another study's data or only significant variants: 19 rebuilt, 30 removed (#652) |
| `splice-candidates.tsv` | 111 splice candidates' scale rows, in the scale table's own columns: 97 on repaired copies and 14 admitted as given (#640) |
| `joint-tests.tsv` | the 33 joint tests the owner removed on 27 December 2026, frozen as decided |
| `review-ogs-00004-00005.tsv` | the 5 Analyses of OGS-00004 and OGS-00005 the screen held, read against their papers and files, with the owner's decision of 27 December 2026 and where it is recorded (`../../gwas-catalog-eas-hybrid/effect-scale-review/README.md` describes the columns) |
| `rescale-ogs-00005.tsv` | GCST009236, approved for `opengwasdb rescale-effects` in OGS-00005 (`undo_sd`, 1,039 events and 2,148 censored from Table S1A); `--plan` with opengwasdb 0.47.0 accepts it |
| `sd-labelled.tsv` | the owner's review of 26 December 2026 of the 187 Analyses labelled `sd`, as #643 gives it: true scale, basis and counts. Two need rebuilding from source rather than rescaling, GCST90295971 and GCST90827693, whose rescaled SEs are too large to store; GCST90292553, per SD of genotype, was then removed (`genotype-sd.tsv`) |

In the first two, `verdict` is what the review proposed and `owner_decision` is what Gibran Hemani (`explodecomputer`) decided on 27 December 2026. Where they differ, the decision stands.

`owner_decision` is one of:

- `keep`, or `keep:erratum` where the evidence doesn't settle the scale: the Analysis stays as published and the Release Erratum lists it;
- `rescale:<basis>`: corrected in the Store by one factor;
- `rebuild:<repair>`: replaced in the splice, from a source repaired by `repair-source`;
- `remove`, or `remove_until_settled` where the Analysis is known to be wrong and its correction isn't;
- for candidates, `admit`, `admit:<repair>`, `leave_out` or `wait`.

A repair or factor was accepted only where the model, the units and the case fraction were each confirmed. The exceptions are the owner's: case counts estimated from the SE, in the rescale table, and the wider cohort's prevalence for three weighted traits.

The owner's rule, 27 December 2026: an Analysis whose file holds only significant variants leaves the Store, and none is admitted. Such a file cannot say what was tested, and completion would fill it in from its hits alone.

`rescale-ogs-00011.tsv` leaves counts blank where the release already holds them. It is the 235 approved on 26 and 27 December, less the six of PMID 37069360, whose units aren't stated, and the six of PMID 39948438, which are rebuilt, plus GCST90012791.

`genotype-sd.tsv` says what each effect needs beyond dividing by sqrt(2p(1-p)), which makes it per allele but not log odds:

- `per_genotype_sd_standardised`: the phenotype was standardised too, so also times 1/sqrt(k(1-k));
- `per_genotype_sd_lmor`: a doubly standardised effect was put through a log-odds conversion meant for per-allele effects, so also times sqrt(k(1-k)).

Both are first-order. They overshoot for a very strong effect: HLA variants reach odds ratios of 14 to 18 for coeliac disease and over 270 for ankylosing spondylitis.

The 16 published Analyses with rounded SEs are rebuilt with `se_from_p`, as the owner decided on #643 on 27 December 2026: GCST005327, GCST008396, GCST90014287, GCST90103632 to GCST90103635, GCST90244669, GCST90704627, GCST90704629, GCST90704630, GCST90704632, GCST90704633 and GCST90704638 to GCST90704640.

`candidates-linear.tsv` holds 35 candidates whose counts are published and whose SE is within 9% of what a linear model on 0/1 predicts, which ADR 0046 §9 converts, and 10 of PMID 37106081 that the owner approved with the cohort's prevalence. The conversion is first-order. It is roughest where cases are rarest: the smallest here has 168.

`derive_effect_scale_decisions` derives the release's three reviewed tables from these files: `effect-scale-decisions.tsv`, `hits-decisions.tsv` and `reviewed-exclusions.tsv`. The scale table takes the rebuilds of `genotype-sd.tsv`'s published rows and the 16 rounded SEs as well. The exclusions hold the removals of `published.tsv` (16) and of `genotype-sd.tsv` (GCST90292553 and GCST90841466), and the 33 of `joint-tests.tsv`: every Analysis `p-value-tests.tsv` declares `joint_2df` that the Store admitted when the owner removed them all, 27 December 2026 (the other two, GCST90016585 and GCST90016590, were already excluded for no build-eligible rows). The list is frozen, so a published drop leaves the tables as they are. An Analysis is decided by one review only, a later removal overriding an earlier decision; `--totals` checks the tables against every decision both ways and prints the totals.

For OGS-00004 and OGS-00005 the owner decided, on 27 December 2026:

- rescale GCST009236;
- rebuild GCST002047 and GCST008396.

GCST002047's odds ratios become log odds by the `or_to_log_or` repair, with rs11584700-A as the check (−0.079). Its deposit does not match Table 1 everywhere: rs2054125-T is 0.104 there and 0.319 in Table 1. Its case and control counts, and the rule for its SEs, rounded to 3 decimals, are still the owner's to decide. The rule for GCST008396's rounded SEs is **undecided**. The review proposes `se_from_p` only where |beta| > SE. GCST007320 (unresolved) and GCST009325 (`fine_as_is`) have no decision in #643's comments.
