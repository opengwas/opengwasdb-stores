- **Manifest Generation builds an Analysis on its reviewed effect scale** (#643, ADR 0046 §9).
  `release_policy.effect_scale_decisions` gives each corrected Analysis its scale, the source
  repair its file needs, its case and control counts, and the source and reason. A listed
  Analysis is built through the method tier that stores its scale, so a rebuild from source gives
  what `opengwasdb rescale-effects` gave the published Store. A decided repair that the
  Analysis's Acquisition Manifest row lacks refuses its resolution, and so does a repair no
  decision names. `effect-scale-screen --decisions` reads the same file. OGS-00011's table (243
  Analyses) is derived from the owner's review by `derive_effect_scale_decisions`.
- **A record whose Top Hits disagree is held unless reviewed** (opengwasdb ADR 0124). It is
  excluded as `hits_disagree_unreviewed`, with its counts, unless `release_policy.hits_decisions`
  lists it. OGS-00011's table lists 38 kept Analyses.
- **A panel-filled source is resolved as the panel's** (opengwasdb ADR 0123). The resolve
  manifest carries `eaf_source` and the publication's ancestry. The Analysis is
  `source_trusted_no_af` and `estimated_from_reference_maf`, with a 1% observed floor. A panel
  source with no publication ancestry is refused.
- **A forced rebuild of a rescaled release goes ahead once its bundle applies the correction.**
  Each rescaled row must carry the corrected scale columns. A `linear_0_1` row must also read
  the repaired copy that the bundle's new `sidecars/source_repairs.tsv` names. GCST90029005 is
  refused when built from its original file (x4.279). `bundle-check` holds that record to
  `analyses.tsv`. An Increment's replacement from a repaired copy carries its row, and the fold
  adds it, creating the file if the bundle has none, so a repair published as an Increment leaves
  the bundle rebuildable. The gate places each correction in publication order, as the fold does:
  a row an Increment published after a correction (a replacement) is held to the corrections
  published after it, not to the one it superseded.
- The Analysis Catalog carries each Analysis's `eaf_source` (`study`, or `reference_panel` when
  some or all of its frequencies are the LD panel's) and `se_from_p_value` (the fraction of its
  scanned rows whose SE was derived from P), read from its Store's `analyses.tsv` with the other
  built measurements, NULL for a Store built before them (#643).
- **A repaired copy is held to the counts it was made with.** The Acquisition Manifest's new
  `repair_parameters` and `source_repairs.tsv`'s `parameters` carry a `linear_0_1` or
  `neff_z_to_log_or` copy's case fraction (and expected effective N), bound to its checksum.
  Generation refuses a copy whose parameters are not those the reviewed counts give, and so does
  the forced-rebuild gate against the row's counts.
- **A repaired copy of a panel-filled file keeps the panel marker**, found by following the repair's
  lineage to the record beside the original. A file completed with `--fill-gaps` keeps the ordinary
  MAF floor; only one with no frequencies of its own takes 1% (owner's decision, 27 December 2026).
- **The owner's removals are enforced in generation.** `release_policy.reviewed_exclusions` lists an
  Analysis the owner ordered out, with its source and reason; it is excluded as `reviewed_exclusion`
  whatever its record says, and may not also carry a scale or hits decision. OGS-00011's table holds
  the paper review's 16 removals and its 33 included `joint_2df` Analyses.
- OGS-00011's scale table gains the three rebuilds from source the review named: GCST90295971 and
  GCST90827693 (log hazard, same source) and GCST90292553 (log hazard, its `per_genotype_sd` copy),
  derived from the owner's 187-row review, now committed as `effect-scale-review/sd-labelled.tsv`.
- **Not measured is never a pass.** A Resolution Record without opengwasdb ADR 0124's Top Hits
  counts is held as `hits_not_measured`, whatever engine wrote it, unless it is the record the
  published Analysis was admitted on, matched by its fingerprint in the Resolution Receipts the
  release and its Increments name.
- OGS-00011's tables take the owner's decisions of 27 December 2026: the 16 rounded-SE Analyses are
  rebuilt by `se_from_p`; the genotype-SD review's 46 published log-odds Analyses by the counted
  repairs `per_genotype_sd_standardised` and `per_genotype_sd_lmor`, with the papers' counts, and
  GCST90672046 by `per_genotype_sd` on the SD scale; GCST90292553 and GCST90841466 leave the Store.
  The two new repairs are counted: their copies record the case fraction. `derive_effect_scale_decisions
  --totals` holds the tables to every decision both ways and totals them.
- The owner's 33 joint-test removals are frozen in `effect-scale-review/joint-tests.tsv`, so a
  published drop no longer makes the reviewed tables look stale. The three counted-repair lists are
  one: `ogstores.bundle.COUNTED_REPAIRS`.
- **A saved render is refused once a reviewed decision its rows carry has changed.** `emit --from`,
  `bundle-check` and `pixi run publish-increment` compare each row's reviewed exclusion, scale (with repair
  and counts), hits decision and direction check, as its receipt recorded them, with the current tables of
  the release config that generated it, and ask for a fresh render where they differ. This holds a
  one-source candidate as well as an open Increment, and an accepted Increment at publication, fresh or
  retried, before anything is written. `pixi run release` runs the same gate
  (`manifest_generation.render_gate`) before Snakemake starts, for a first build and `--config force=1`
  alike; a built release passes. On a host with no resolution root, as in CI, `bundle-check` prints
  `UNCHECKED` for the receipt checks it could not run and passes; `emit`, `publish-increment` and
  `release` run them. A receipt now records the resolved config path and the tables it
  recorded; one from before cannot be compared and asks for a fresh render. A built release, a published
  Increment and a publication whose Store is already swapped are not compared.
- **A panel-filled Analysis needs a reviewed direction check** (ADR 0046 §8). `release_policy.direction_checks`
  records, for the sha256 of the file resolved, the study compared, the variants, the correlation and the
  outcome. `passed` admits it, `related_only` (agreement with a related trait, not the same one; a negative
  correlation only with `negative_expected: yes` and a reason saying why it is expected) and `none_exists` admit it `unverified`, `failed` excludes it as
  `orientation_failure`, and no row excludes it as the new `orientation_unreviewed`; the engine's own
  `unverified` no longer passes it. OGS-00011's table holds only #640's recorded comparisons: GCST90000512
  passes and 49 fail.
