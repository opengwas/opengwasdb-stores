# Release identity test suite

Tests for `ogstores.release_identity` (#627), under the ruling recorded in
[ADR 0045](../../docs/adr/0045-increment-bundles-add-and-remove-analyses-under-one-store-id.md)
(amendment of 17 Dec 2026): a served `release_id` names one content for good.

Every fixture is synthetic, in its own temporary directory. Fake Stores are
directories whose `info.json` the stubbed `opengwasdb info` reports, and whose
`data.bin` stands for their content fingerprint. No engine runs.

## Seams and what each catches

1. **`plan`**: the first identities are unchanged (`<id>`, `<id>-completed`). A
   declared `release_revision: N` gives `<id>-rN` and `<id>-rN-completed`. A
   revision that is not a whole number of 2 or more is refused.
2. **`register_release`**: a staged Store that claims a served `release_id` is
   refused before anything is replaced. This covers a separate staging root
   against the registry, the completed identity, an archived predecessor and a
   forced rebuild with changed content. The live Store, its Validation Record
   and the staged output are left as they were. Unchanged content (equal
   fingerprints) may keep its identity, and a fresh revision publishes and
   records `observed.release_id`.
3. **Producers (OGS-00011's case)**: a successful completion record by
   superseded engine `45ea0397`, with its output staged, is refused by
   `register`, by the release preflight (`run.refuse_superseded_outputs`, run
   inside `prepare_release_run`) and by `resume_argv_for_completion`. A record
   that names no exact engine commit is refused too. An ordinary retry, a
   validate re-run by a newer engine, a forced rebuild, and output a register
   record already published are let through.
4. **Retry**: a checkpoint started under a revision resumes under it. Once the
   recipe declares a new revision, a checkpoint started under the old identity
   is refused. A refused publication leaves another Store's registry record and
   tree as they were.
5. **`release_identity.resolve`**: a pinned `(store_id, release_id)` resolves to
   the live or the archived Store that `info` reports it for, before and after a
   manual rollback. A pin that no Store reports, or that more than one reports,
   is refused, and another Store's tree is left alone.

Each guard was proved by mutation: with any one of them disabled, the suite fails.
