# Increment Bundles

Tests for ADR 0045 (#546): an Increment Bundle, `stores/<id>/increments/<nnnn>/`,
changes a validated Reference-Completed Hybrid's membership under the same Store
id. They run at the public entry points, with small fixture bundles and Artifact
Roots in a temporary directory; nothing reads the real `stores/` or `/data`.

Covered by `tests/increments/test_increments.py`:
- **The contract** (`bundle.check`, and `bundle-check` through
  `manifest_generation.check_bundles`): a candidate increment passes and leaves
  `analyses.tsv` as it was; the increment's columns must be the bundle's; an id
  already in the bundle is refused unless declared a replacement or re-admission; numbering,
  at most one open increment, and stray entries; only a validated
  Reference-Completed Hybrid takes one; drops name admitted Analyses and a
  defect drop needs an erratum; `require_added` must be admitted; sidecar
  headers and ancestry evidence; acceptance bound to the reviewed ids and to
  `content_sha256`, so an edit after acceptance fails; an accepted increment
  carries an attested `source-record.json`; status transitions; a published
  increment carries its `published` block, and its rows are folded as declared.
- **Replacements and re-admissions** (`TestReplacementsAndReadmissions`, ADR 0046 §8, §11;
  #643): an increment that adds, replaces, re-admits and drops passes, with the
  bundle's superseded rows kept in `superseded/`; each refusal is named (an
  undeclared held id, a replacement of an excluded or unknown id, a re-admission
  of an admitted or dropped one, a declared id without its row, a row refused at
  resolution, a changed trait, sample or publication column, an undeclared case
  count, a column off the may-change list, an id declared twice or also dropped,
  a malformed entry, a replacement without an erratum, a correction beside them).
  `TestAnIncrementWithNeitherDeclarationIsUnchanged` holds an ordinary
  increment's acceptance digest and the emit's bytes to their values before #643.
- **The fold** (`ogstores.increment.fold`): rows appended with `analysis_index`
  continuing, drops' exclusion columns set in `analyses.tsv` and
  `quality_checks.tsv`, a drop row appended to `exclusions.tsv`, every other
  byte kept; the folded derived manifest is the spliced order; a later
  increment may drop an earlier addition.
- **The amendment check** (`ogstores.amendment`): an open increment changes no
  published membership; an undeclared row is refused and points to an
  Increment Bundle; a published increment with both `work/` files rewritten
  passes, a later drop included; an exclusions file the publication did not
  rewrite, or `work/` files whose sha256 no increment recorded, are refused;
  `increment_changes` accepts exactly the declared increment, checks a splice
  report's `added`, `dropped` and `n_analyses_after`, and refuses an undeclared
  change beside it.
- **The emit's increment mode** (`emit.emit_increment`, `emit --increment`):
  writes only `increments/<nnnn>/` as a candidate and leaves the staging area
  clean; refuses a bundle that is not validated, one with an open increment, a
  `require_added` id that is not admitted, and a row whose checksum is a bundle
  row's, writing nothing; the command line emits a rendered increment and a
  drop-only one; `generate_candidate.registered_analysis_ids` is what an
  increment run skips.
- **The attestation writer** (`python3 -m ogstores.source_record`): writes
  `source-record.json` from the records and the owner's attested digests, with
  an explicit-null `reference_panel_sha256`; refuses without `--attested-by`,
  `--variant-reference-sha256` or `--ld-panel-digest`, when the rsID policies
  disagree, when a row's assembly differs, when a build took a reference panel
  without its attested digest, and when the increment is no longer a candidate.

- **Review round 2** (`TestRoundTwoFindings`, `TestTheAttestationWriterRoundTwo`):
  a malformed `exclude_from_build` refuses through `manifest.classify_exclusion`;
  the emit refuses by the contract's own `increment.eligibility_errors`; a
  header-only `analyses.tsv`, blank ancestry evidence, an empty `evidence` and
  malformed digests refuse; a splice report must list `added` and `dropped`; an
  unreadable published declaration refuses the membership check; `bundle.check`
  holds increment transitions against the previous bundle and refuses a removed
  increment; an added row needs its `quality_checks.tsv` and `exclusions.tsv`;
  folded rows keep increment order across increments; `source_readiness.tsv` is
  not folded; a forced rebuild restarts the baseline; a hand-edited exclusion
  reason refuses; the roster is reconciled exactly and read strictly; the
  attestation writer writes through `register.write_text_atomically`, and
  refuses a blank `source_genome_build` and a declared Indexed Variant Subset
  without its record.

Covered by `tests/increments/test_correction.py` (#626's first slice, ADR 0045's
17 December amendment), with the shared fixtures above and, for the study-count
case, the generator's own reviewed-input reader and header owner
(`manifest_generation.candidate_workflow`):

- **The rehearsal** (`ogstores.correction.rehearse`, in memory only):
  - one active row per id, renumbered in splice order, with sidecar rows swapped by id;
  - kept rows and old exclusions unchanged, and no removal exclusion added;
  - a correction mixed with an ordinary add or drop refuses;
  - eligibility is read again from the bytes the fold judges;
  - the folded outcome is checked: exactly one active row per retained and corrected id, no
    exclusion for an active id, one row per Analysis in a one-row sidecar;
  - a line separator (U+2028) inside a retained field stays in its row, and the folded table
    passes the strict reader and the build manifest;
  - a rebuild's derived manifest names each id once;
  - acceptance stays bound to the bytes, and the rehearsal is byte-stable and writes nothing.
- **The ordinary entry points.** `increment.check`, `bundle-check`, the amendment check and
  `increment.fold` refuse any `corrections` key, whatever its value (null, empty, a mapping or
  a list). The fold takes no replacement from its caller. No publication module imports or
  folds the rehearsal.
- **The declaration.** Each entry is exactly `{analysis_id, outcome, reason}`. A list outcome,
  an unknown key, an integer id, a missing or blank reason, a duplicate and an unknown outcome
  are each refused by name. A repeated key, in an entry or `corrections` itself, refuses even
  after acceptance. So does one a YAML merge, a `!!value` tag or a key SafeLoader constructs
  from a tagged node repeats, at either level, by the digest and the rehearsal alike. The
  digest refuses an unreadable or absent declaration. An unambiguous merge keeps the accepted
  digest and folds, and so does a single constructed key. An unhashable key still refuses by
  name. An ordinary declaration's repeated key reads as before.
- **The emit.** `emit --increment --from` refuses a rendered `corrections` key, null or a real
  declaration, and writes nothing (`test_increments.py`).
- **The right to replace.**
  - No re-admission and no new id.
  - No undeclared replace.
  - A removal stays a drop.
  - A material change points to a new Store ID.
  - The headline sample size is kept.
  - Any other changed column is refused as unsupported, not as material.
- **Sidecars by id.**
  - A row in every sidecar the predecessor had one in.
  - No duplicate or foreign rows.
  - No exclusion row for an active replacement.
  - The target identity unchanged.
  - The source identity checked across sidecars, against the manifest or any predecessor row,
    and refused when there is no predecessor identity to check it against.
  - Multi-row sidecars keep every other Analysis's rows.
- **A repeated correction.**
  - The second correction supersedes the first, whose evidence stays in its own directory.
  - A predecessor changed after it was folded refuses the next correction.
  - Supersession needs the actual replacement row: a published increment that declares an id
    without carrying it supersedes nothing, so its predecessor's evidence is still checked.
  - Each id keeps one entry in the folded manifest and sidecars.
  - A malformed or null historical declaration refuses before it can supersede.
- **A withdrawn correction.**
  - After a withdrawn 0001, an unrelated 0002 rehearses, and so does a 0002 correcting the
    same id. The withdrawn rows supersede nothing and stay in their own directory.
  - Only its declared, carried ids are spared the collision check. An undeclared held id
    still refuses, and so does a malformed withdrawn declaration.
  - A withdrawn mixture is history: its new id does not block a later rehearsal, even after
    a later verified ordinary publication admits it. An id held at withdrawal, or held through
    a later correction or an unverified row, still refuses.
  - It is never rehearsed. `increment.check` and `increment.fold` still refuse, and a later
    ordinary add of a held id is still refused by §2.
- **The study-count case**, on a bundle regenerated through the generator's header owner, with
  the fraction exclusions #618 already reviewed:
  - the reason must equal the independently reviewed one, in the row and in the declaration;
  - the reviewed reason is found by the generator's `source_analysis_id` key, falling back to
    the public id;
  - a fraction reason is never replaced by a study-count one;
  - a reviewed reason holding U+2028 folds intact;
  - a remaining study-count N refuses, and so does a headline change;
  - both fraction exclusions stand, apart from the study-count one and the build exclusion;
  - given the reviewed mapping, every active opt-out of per-variant N is a reviewed one;
  - an imputation correction leaves the fraction exclusion as it is;
  - a legacy bundle without the column is directed to regenerate from its reviewed inputs.

The end-to-end run of `generate-candidate --increment` (resolve, render, emit
through the entry point, with the fake resolver as the only stand-in) is in
`tests/phase-b-candidate/test_phase_b_candidate.py`, `IncrementEndToEndTests`,
where the fixture and the fake resolver live.

Run alone:

```sh
pixi run -e dev python3 tests/increments/test_increments.py
```
