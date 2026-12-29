# A shared Hybrid takes Analyses from several Source Collections

## Status

**Two exceptions to §1 were decided by the owner on 29 December 2026**: see
[the amendment below](#amendment-29-december-2026-two-exceptions-to-1).

**Accepted** by the owner, Gibran Hemani (`explodecomputer`), on 27 December 2026
([#646](https://github.com/opengwas/opengwasdb-stores/pull/646)). On 25 December they had agreed to
relax the one-source rule so that legacy OpenGWAS datasets can join the per-ancestry Hybrids.
Nothing here is implemented until the registry and engine changes under Consequences land.

Amends:

- [ADR 0028](0028-store-family-tier-retired.md), which kept ADR 0010's rule that a Store
  Release is built from one Source Collection;
- [ADR 0036](0036-manifest-generation-is-one-pipeline-fed-by-source-connectors.md), on what
  acquisition may change in a file;
- [ADR 0045](0045-increment-bundles-add-and-remove-analyses-under-one-store-id.md): §1 and §3,
  which hold an Increment to its bundle's own release config; §2, which refuses to re-admit an
  excluded audit row or to replace an Analysis; and its 17 December amendment, whose corrections
  cannot change a scale.

The owner's rulings of 26 December 2026 it builds on: a study with no allele frequency
takes the EUR LD panel's (#640); the legacy datasets and #640's go in one splice; and OGS-00011's
mislabelled effect scales (#643) are corrected at that splice, not before. On 27 December the
owner chose how an SE its source rounded is repaired (§9).

## Context

OGS-00011 (EUR), OGS-00032 (EAS) and OGS-00033 (AFR) hold GWAS Catalog Analyses of mixed
traits, grouped by ancestry. Legacy OpenGWAS holds curated datasets of the same kind. Its
public catalogue lists 603 in `ieu-a` and `ieu-b`, and 427 of them have no study with a
matching PMID in our GWAS Catalog candidate table. 209 of the 603 record no PMID, so 427 is an
upper bound. A second set of Hybrids for them would split one ancestry's traits across two
Stores, with no Rho Matrix between them.

Four things stop them, and #640's studies, joining today:

- **The one-source rule**, in the ADRs above.
- **Genome build.** Legacy GWAS-VCFs are on GRCh37. A splice refuses an Analysis whose source is
  not on the Store's reference assembly (opengwasdb ADR 0112 §3). A build that mixes assemblies
  drops any variant key declared under both, with every association on it, the Store's existing
  ones included (opengwasdb `layouts/hybrid/key_table.py`, `resolve_keys`).
- **The Increment's config.** ADR 0045 §3 refuses any config but the bundle's own.
- **Excluded audit rows.** #640's studies are already in OGS-00011's bundle, excluded as
  `no_build_eligible_rows`, and ADR 0045 §2 never re-admits an excluded row.

Separately, 327 of OGS-00011's 3,317 Analyses need their effect scale corrected or checked (#643).
In 240 the stored beta and SE look off by one constant factor per Analysis, with Z right. Most of
those still need confirming in their papers.

## Decision

### 1. What defines a shared Hybrid

A **shared Hybrid** is a Hybrid Store Release of unrelated studies in one ancestry. It is
defined by its ancestry, its reference inputs, its resolver settings and its admission policy,
not by where its files came from. It may take Analyses from several Source Collections.

Every other Store keeps the one-source rule. A large set from one study or biobank (UK Biobank,
MVP, FinnGen, a proteomics panel) stays its own Store.

### 2. One policy for every source

- Every Analysis passes the same ancestry gates, MAF floor, orientation check, effect-consistency
  check and Store Composition Rule, whatever its source. §8 says what changes for a study that
  reports no allele frequency.
- Reviewed per-Analysis tables, such as score declarations and exclusions, may differ by Source
  Collection. The settings digest therefore separates shared policy, which must match the
  bundle's, from per-collection tables, which are recorded.
- Resolution Records stay in each Source Collection's own Resolution Area.
- An Increment Bundle may take from **several** Source Collections. Each row names its own, and
  the declaration lists them with their snapshots. One splice costs several hours however few
  Analyses it adds, so one splice per source would pay that again each time. The Store's sources
  are the set its bundle and published increments name.

### 3. Sources are lifted to GRCh38 before they are resolved

A shared Hybrid reads GRCh38 sources only. A GRCh37 source is converted during acquisition to a
GRCh38 GWAS-SSF file, which is the form EBI's harmonised files already take.

- The conversion lifts with `bcftools +liftover`, which checks alleles against both reference
  sequences, realigns indels and swaps REF and ALT where GRCh38 carries the study's ALT. On two
  legacy files it agreed with OpenGWASDB's lift on all 10,071,898 SNPs that both placed.
- It filters nothing on frequency, imputation quality or significance.
- A sparse source (a targeted array, or a published subset of rows) still joins, named in the
  release's not-imputed table so that completion leaves it Observed-Only.
- Each row keeps its source position and alleles, sample size and rsID.
- The Acquisition Manifest records the original's location and checksum, the chain file, the
  two reference sequences, the converter's version, and the count of rows lost, by reason.
- The original is kept. ADR 0036's deletion of a filtered original does not apply.

### 4. Identity and duplicates

- An Analysis keeps its source's ID: `ieu-a-835`, `bbj-a-1`, `GCST…`.
- **Same data under two IDs:** the Analysis already in the Store stays, and the other ID becomes
  an alias. A matching PMID and sample size only nominates a pair. The decision compares the
  statistics.
- **Different data for one trait** (another sex, another freeze, a newer meta-analysis): both
  enter, and a reviewed table names the successor where there is one.
- Aliases and successors live in one reviewed table here, which the Analysis Catalog carries and
  the Data API reads.

### 5. Ancestry labels that disagree

Assigned Ancestry is still measured, never copied from a label. But some consortium files report
a reference panel's allele frequencies in place of their own, and those fit that panel whatever
the sample was. So an Analysis whose source label is mixed, or names another ancestry, does not
enter a single-ancestry Hybrid on its fit alone. It is excluded, or a reviewer admits it with a
recorded reason. Mixed studies go to a multi-ancestry Observed-Only Hybrid.

### 6. Redistribution terms are an admission gate

A public Store serves its associations and is downloaded whole, so admitting an Analysis
republishes its data. Each Source Collection records its terms, their URL, the date they were
read, and one of:

- `permitted`: the terms, or written permission, allow it;
- `refused`;
- `unknown`.

Only `permitted` enters a public Store. **Having been in legacy OpenGWAS is not evidence.**
Where legacy held a permission, that permission is the evidence, and it is recorded.

The owner confirmed on 26 December 2026 that OpenGWAS has permission for its PGC and SSGAC
datasets, so the 26 of them planned for OGS-00011 are `permitted`.

### 7. If splicing is not ready

If the staged add (#568) has not passed by 28 February 2027, a shared Hybrid may instead be
rebuilt from the union of its sources **under its existing Store ID**, provided every kept
Analysis's row and the Build Recipe are unchanged. It gets a fresh `release_id`, and the previous
release is archived. ADR 0045 would otherwise require a new Store ID.

### 8. Studies with no allele frequency

- The LD panel's frequency stands in, by variant and allele, and is marked as the panel's in the
  source file, the bundle and the Store. A variant not on the panel has none, and is dropped.
- Assigned Ancestry is the publication's (`source_trusted_no_af`). Fitting the panel's own
  frequencies would always return the panel's ancestry, so no fit is made or recorded.
- Effect direction is checked against an independent study of the same trait where there is one.
  An Analysis whose direction is contradicted stays out. One with nothing to compare is admitted
  with `eaf_orientation = unverified`, never `passed`. The comparison is a reviewed table,
  `release_policy.direction_checks`, bound to the checksum of the file resolved: it records the
  study compared, the variants, the correlation and the outcome, or that no comparison exists.
  Agreement with a related trait, not the same one, is `related_only` and admits it `unverified`; a
  negative correlation counts as agreement only where `negative_expected` is `yes`, with the reason.
  A panel-filled Analysis with no row for its file stays out (`orientation_unreviewed`): the
  engine's `unverified` is not a finding (#643 final review).
- The observed MAF floor is set explicitly at 1%, not derived from the panel's frequencies.
  **Owner's decision, 27 December 2026:** only a file with no frequencies of its own takes the 1%
  floor. A file `panel-frequency --fill-gaps` completed, which keeps the frequencies it reports and
  takes the panel's for the rest, keeps the release's ordinary floor (0.5% for OGS-00011). The
  frequency record's `fill_gaps` tells the two apart; both are `reference_panel`.
  **Owner's decision, 27 December 2026 (MAGIC, #643):** MAGIC's GCST90002232 and GCST90002244, whose
  own frequencies are 1000 Genomes', keep the study's beta and SE and take a 1% observed floor
  through `release_policy.maf_threshold_overrides`, raised from 0.5%. The ruling names these
  Analyses only; it sets no rule for other sources whose frequencies are a panel's. GCST90002227
  and 238 were named in the same ruling but already had stricter reviewed floors, 4% and 2.5%
  (opengwasdb#371), so they stay as published.
- A repaired copy of a filled file keeps the panel's marker. Its record sits beside the filled
  original, so generation follows the repair's lineage checksum by checksum: the copy's checksum,
  the original's that its Acquisition Manifest lineage names, and the record that names that one.
- **An excluded audit row may be re-admitted** by an Increment that names it, says what changed
  and carries its new evidence. The old row and its reason stay in the increment's record. The
  bundle still holds one row per `analysis_id`. A row dropped as a defect is not covered.

### 9. The declared effect scale is tested

- Before resolution, each Analysis's declared scale is tested against its source's own SEs. One
  that is held or untested stays out until a reviewer records its scale, source and reason in a
  reviewed table. Generation enforces it: a new Analysis is resolved only on a screen `pass` bound
  to its file's checksum, or a reviewed decision; one still on the file and scale its Store
  published it from needs neither (#643 final review).
- A case-control Analysis that is clearly linear on a 0/1 outcome is converted: beta and SE times
  `1/(k(1-k))`, with `k` the proportion of cases. The conversion is approximate, and is recorded.
- The generator reads the same table, so a later rebuild from source gives the same scale.
- **A source with a known fault is repaired in a copy, during acquisition,** and the Acquisition
  Manifest records the fault, the repair and both checksums. Nine repairs are allowed (#643):
  - an SE its source rounded to a few values is blanked, except where P is 0, so the engine derives
    it from the published beta and P (owner, 27 December 2026);
  - effects per standard deviation of genotype are divided by `sqrt(2p(1-p))`, variant by variant;
  - the linear 0/1 conversion above;
  - an effect written as `z/sqrt(2pq Neff)`, with `Neff = 4Nk(1-k)`, is doubled to log odds;
    the repair refuses a file whose SE-implied Neff differs from the reviewed counts by over 15%
    (owner, 27 December 2026);
  - where METAL's `HetPVal` is 1, an SE beside a single cohort's Firth P is blanked as in the
    first repair; every other row keeps its precision (owner, 27 December 2026);
  - effects per standard deviation of genotype on a standardised phenotype are multiplied by
    `1/(sqrt(2p(1-p)) sqrt(k(1-k)))`: per allele, then linear on 0/1 to log odds. The repair refuses
    a file whose median SE times `sqrt(N)` is more than 5% from 1 (owner, 27 December 2026);
  - effects per standard deviation of genotype that a log-odds conversion for per-allele effects
    has already scaled by `1/(k(1-k))` are multiplied by `sqrt(k(1-k))/sqrt(2p(1-p))`. The repair
    refuses a file whose median SE times `sqrt(N)` is more than 5% from `1/(k(1-k))` (owner,
    27 December 2026);
  - a Z-score written as the effect (`z_to_beta`) becomes `beta = z/sqrt(2p(1-p)(n + z²))` and
    `SE = 1/sqrt(2p(1-p)(n + z²))`, with `p` the row's frequency and `n` its sample size; P stays
    (owner, 27 December 2026, for GCST90278651 to GCST90278674). It reads the copies we hold (z in
    `beta`, SE 1) or the GWAS Catalog's corrected copy (a z-score column, SE blank), whose z-score
    column becomes `beta`, and refuses a file in neither form, or whose `|z|` differs from the z of
    its P by over 1e-5 in more than 1 row in 10,000, or, in the corrected form, whose SE is
    anything but missing. A row with no usable z, frequency or `n` is blanked and counted. The result is per SD of the trait **estimated from Z-scores**: built
    `sd` with `original_effect_scale` `z_score` and `original_sd_method` `declared_standardised`,
    the one method that divides by no SD, so no estimated SD divides it again. `declared` there is
    the repair's, not the source's: `z_score` and the copy's `source_repairs.tsv` row (fault
    `effect_is_a_z_score`) say so in the bundle, the Analysis Catalog's `effect_scale_note` reads
    "per SD, estimated from Z-scores" from that row, and an Increment's replacement of them
    declares that fault, and its Release Erratum lists it in those words;
  - an odds ratio written as `beta` and negated where harmonisation swapped the alleles
    (`or_to_log_or`) becomes `beta = sign(beta) ln|beta|`, the log of `|beta|^sign(beta)`; its SE
    is already on the log scale and stays. The repair refuses a file whose median `ln|beta|` is
    more than 0.05 from 0, its `|beta|` not centred on 1, or one with an `odds_ratio` of its own
    (owner, 27 December 2026, rebuild GCST002047; the repair is the review's proposal).

  A scale-changing repair multiplies an interval only when its bounds enclose beta on the beta
  scale. Otherwise it blanks the interval and counts it. No repair takes away a precision the
  engine could use: a row it can't use already is kept as it is and counted, and a file where the
  repair would leave a usable row without one is refused. The Neff factor of 2 is fixed by the
  derivation, not entered in the review. Several files are each read by a process of their own:
  read in threads of one process they serialise on its GIL (8 of OGS-00032's files: 242 s, 22 s).

- **Implementation note (#647; how the check works, not an owner's ruling): the file's `n`.** The
  engine estimates the phenotype SD from the recorded `sample_size` alone (`opengwasdb/build/resolve.py`),
  so a wrong total mis-scales every effect: the MZ twin studies (ieu-a-1041 to 1048) record 30,717
  people where their files count about 13,150 pairs, which stores their effects up to 1.6 times too
  small. `effect-scale-screen` therefore compares each file's own `n` with the recorded total in its
  one read, and reports the implied SD under each. It flags a file whose `n` is the case count, whose
  `n` is one value more than 2% from the total that fits the SEs worse than the total does, or whose
  largest `n` is below the total, or typical `n` above it, by more than 5%. A largest `n` above the
  total is not enough: a meta-analysis's variants from extra cohorts reach well past it
  (GCST002216, twice). A mismatch does not say which side is wrong (Loh's BOLT studies record the
  effective N their SEs fit), so the check also names the N whose implied SD fits the declared scale
  (`n_fits`: log odds as the scale verdict judges them, SD units within 5% of 1), and says `unclear`
  when neither or both do. On the 155 published studies the data session judged by hand (78 file
  right, 30 recorded right, 47 unclear) it agrees on 140 and never names the other side; it calls 12
  of the 108 judged ones unclear, and 3 of the 47 unclear ones a side. On the 970 planned files (387 with an `n`) the check flags 72, 68, 62, 54 and
  51 at 2%, 3%, 5%, 10% and 20%. At 5% that is 59 of the 65 the data session found by hand and 3
  more; the 6 it misses are 2 to 4% off, have no `n`, or count their cases twice. Generation holds a
  flagged new Analysis until `release_policy.sample_size_overrides` corrects its total,
  `sample_size_column_exclusions` sets its file's `n` aside, or `sample_size_confirmations` finds
  both right for those bytes; a screen row made before the check holds it as out of date. Of OGS-00011's 3,317 published files
  (1,356 with an `n`), the same setting flags 215: 21 already column-excluded, 20 log odds, and 174
  on SD units with an estimated SD. §11 does not let a replacement change a quantitative total, so
  those are the owner's to decide.
- **Implementation note (#647; how a reviewed row says it, not an owner's ruling): a source already
  per SD.** Some sources publish effects per SD of the trait already (GIANT's BMI and waist or hip
  studies, from inverse-normal residuals). Their SEs, inflated by genomic control, imply an SD of 1.1
  to 1.5, so the study design's tier would estimate that SD and divide again, storing effects 1.1 to
  1.5 times too small. A decision row says so with the decisions table's optional trailing columns,
  `original_sd_method` `declared_standardised` (scale `sd`, no repair, no counts) and `implied_sd`.
  The study is then built `sd` / `sd` / `declared_standardised`: nothing estimated, nothing divided.
  It is named study by study with a source and reason, never by a rule for every source labelled
  SD, because the label is wrong for some (ieu-a-27's `g`). A wrong declaration is caught before
  resolution: the screen must have measured the implied SD of the file's bytes, carried to the total
  the run uses (the screen measures at the recorded total, so a `sample_size_overrides` total moves
  it by the square root of the ratio). Inside the screen's own band for an implied SD that fits its
  scale, (0.9, 1.1), that is enough; outside it the row must state, in `implied_sd`, the value the
  reviewer accepts, within 1% of the measurement, so a different file is reviewed again. A table
  without the columns reads them blank, and the receipt's contract records them only where given,
  so a receipt made before them still matches; only the declared studies' records resolve again.

### 10. A wrong scale is corrected in the Store, without a rebuild

- **Values.** The engine's `rescale-effects` (opengwasdb ADR 0122) multiplies stored SE by one
  factor per Analysis, everywhere the release holds it: the Dense plane, the Overflow in both
  orders, the Top-Hit Index tiers and the Indexed Variant Subsets. Beta is `z × se`, so it
  follows. An imputed cell takes the same factor, because its SE is proportional to the observed
  ones (`completion/block.py`). Z, P, EAF, N, `r2_pred`, Clumps and Rho do not change.
- **The factor is computed, never typed.** The reviewed table says why the scale is wrong, and
  the engine works the factor out: `original_sd` where the build divided a log odds or log hazard
  effect by an SD it should not have; `original_sd/(k(1-k))` for a linear 0/1 effect, with an
  `original_sd` of 1 where the build divided by none.
- **Metadata.** `stored_effect_scale`, `original_effect_scale`, the `original_sd` columns,
  `sample_size_kind`, `n_cases` and `n_controls` change with it. This is a new correction outcome,
  `effect_scale_corrected`, beside ADR 0045's two. No other column may change. A factor of 1, where
  only the label was wrong, is allowed.
- **Precision.** SE is `float16`, so the result is rounded twice. On three Analyses of OGS-00011
  (15.8 million observed cells), stored SE times `original_sd`, rounded again, was within 0.09% of
  the source's SE, against 0.05% for a rebuild.
- **Proof.** Every changed cell is the old one times its factor, rounded; every other cell, and
  every other Analysis, is unchanged. The release gets a fresh `release_id`, a lineage entry and a
  Release Erratum, and the previous one is archived.
- **Order.** The rescale is published as its own release immediately before the splice, which
  takes it as its parent. A correction still stands alone (ADR 0045), and no new rule is needed to
  combine the two.
- An Analysis whose scale the review has not settled is left as it is and listed in the erratum.

### 11. An Increment may replace an admitted Analysis

Some published Analyses need rebuilding, not rescaling: their Z is wrong, or no one factor
corrects them. About 70 of OGS-00011's do (#643). ADR 0045 §2 refuses a replacement, and only
because two rows would then share an `analysis_id`.

- **The same Analysis, corrected.** A replacement keeps the `analysis_id`, publication, trait and
  sample. Only its source file's repair (§9), its resolution and what follows from them may change.
  A different trait, sample or publication is a new Analysis with its own ID.
- **A study's licence may be corrected.** A replacement may change `license` only to the licence
  its Source Collection's licence table gives the study. It may change it only from the
  collection's old blanket text (`collections.tsv`) or from a licence an earlier revision of that
  table gave the study. Any other change is refused. The row was wrong; the study is the same. A
  licence is not a build input, so a changed licence alone is no reason for a replacement, and it
  is never in `repaired`. **Orchestrator's ruling, 28 December 2026**, made to carry out the
  owner's decision on #647 to record every study's licence.
- **Declared.** `increment.yaml` lists each replacement with its `analysis_id`, the fault and an
  issue. Its row and evidence are in the increment, like an added one's. The owner's acceptance
  covers it.
- **One row per ID.** At publication the new row takes the old one's place in `analyses.tsv` and in
  every sidecar. The old row and its evidence are kept in the increment's directory, and the
  previous release is archived. §8's re-admitted rows are folded in the same way.
- **One splice.** The engine drops the old Analysis and adds the new one in a single invocation
  (opengwasdb ADR 0112), so an Increment may add, replace and drop together. A correction made in
  the Store (§10) still stands alone.
- **Order.** The spliced release holds replacements after the kept Analyses, with the added ones,
  so an `analysis_index` can move. It is release-scoped already.
- **Refused:** a replacement whose repaired source fails resolution or a Quality Check. The
  owner then decides whether the published one is dropped as a defect or left as it is. It never
  vanishes because its replacement failed.
- Every replacement is listed in the Release Erratum.
- **A reviewed floor may rise.** A replacement keeps its resolved MAF and INFO floors, except where a
  reviewed table names the Analysis, the new floor and the reason, and the floor rises. The
  declaration records it (`moved_filters`, with `filter_evidence` the reason), and that move is the
  replacement's change: it may keep its published source. **Owner's decision, 27 December 2026:**
  MAGIC's SE-from-P repair is withdrawn. Its four keep the study's own beta and SE from the original
  file. GCST90002232 and 244 are replaced, their floor moving from 0.5% to 1%; GCST90002227 and 238
  stay as published, already on that beta and SE at stricter floors, so the replacements are 82.


## Considered options

- **Separate legacy Hybrids, one per ancestry.** Needs no rule change and no splice. Rejected: it
  splits each ancestry across two Stores and leaves duplicates unresolved.
- **Read the GRCh37 VCFs directly in a mixed build.** Rejected: it drops keys declared under both
  assemblies, and a splice cannot take them.
- **Relax the splice's assembly rule.** Rejected: a splice cannot tell which existing keys a new
  GRCh37 source would have collided with.
- **Rebuild the mislabelled Analyses from source, as replacements in the splice.** Rejected for
  the 240: it costs hours and gains 0.04% of precision. It remains the route where Z is wrong or
  one factor is not enough (§11).
- **Correct the scale label only.** Rejected: beta and SE would stay wrong, and the vocabulary has
  no name for SD units of a 0/1 outcome.
- **Drop the one-source rule everywhere.** Rejected: for a single-study Store it is a useful check.

## Consequences

- The registry implements §8 to §11, and the engine gains `rescale-effects` (§10) and marks panel
  frequencies (opengwas/opengwasdb#609). The splice waits for all of them, and for #568.
- `CONTEXT.md` gains **Shared Hybrid**. **Release Manifest**, **Acquisition Manifest** and
  **Increment Bundle** change to match. The implementing pull request makes those edits.
- `gwas-vcf-to-ssf` (#642) writes the lifted files of §3, `panel-frequency` (#644) fills the
  frequencies of §8, and `effect-scale-screen` (#645) makes the test of §9.
- The labels and descriptions of OGS-00011, OGS-00032 and OGS-00033 stop saying "GWAS Catalog".
- Consortium releases can join by the same route, each as its own Source Collection, once §6
  permits them.
- Some legacy datasets may not be admissible until permission is found or obtained.

## Amendment, 29 December 2026: two exceptions to §1

**The owner's decisions** *(owner)*, made by Gibran Hemani (`explodecomputer`) on 29 December 2026 and
recorded on #647 ([first](https://github.com/opengwas/opengwasdb-stores/issues/647#issuecomment-8187834289),
[second](https://github.com/opengwas/opengwasdb-stores/issues/647#issuecomment-8189557167),
[approval](https://github.com/opengwas/opengwasdb-stores/issues/647#issuecomment-8190333018)):

1. **OGS-00009 takes several UK Biobank sources.** Beside ukb-b it takes, in one Dense splice: 674
   datasets from ukb-d, 124 from ukb-a, 107 from Mbatchou 2021 (PMID 34017140) and 249 metabolites from
   Zoodsma 2025 (PMID 41044249), of which only the N = 434,646 European analysis.
2. **Biobank Japan joins OGS-00032.** The 220 East Asian studies of Sakaue 2021 (PMID 34594039), and
   the 40 legacy bbj-a datasets the approved mapping table gives it, join the East Asian Hybrid,
   though a large set from one biobank otherwise gets its own Store.

Every other Store keeps §1.

**How it is applied** *(this amendment)*:

- **OGS-00009 is not a Shared Hybrid**, and declares no `shared_hybrid`. Its exception is a constant,
  `increment.SEVERAL_SOURCE_STORES`, not something a bundle can declare. It names the five data
  sets, and `bundle-check` refuses an Increment row that is in none of them. ukb-b, ukb-d and ukb-a are
  known by their id prefix. The two studies are known by PMID, and Zoodsma's by its sample size too, so its
  N = 450,015 set is refused.
- Which 107 of Mbatchou's 161 datasets, and which of ukb-d's, is the owner's per-dataset table. The
  acceptance of the Increment binds those ids. This check doesn't.
- An Increment that admits rows to OGS-00009 names each row's Source Collection and lists each
  collection with its redistribution terms, as a Shared Hybrid's does (§2, §6). It gives no
  `shared_policy_digest`, because OGS-00009 pins no shared policy.
- **OGS-00032 needs no new check.** No code tests whether a source is one biobank: §1's last paragraph is a
  rule for reviewers, and this amendment records the exception to it. The Store must still be declared a
  Shared Hybrid before it takes a second Source Collection.

**Proposed, not decided:** OGS-00009 was made by its own generator and has no resolution receipt, so
nothing compares the new rows' admission policy with its own (§2). The Increment's review should say
which gates its rows passed.
