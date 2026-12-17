# Release identity test suite

Tests for `ogstores.release_identity` (#627), under the ruling recorded in
[ADR 0045](../../docs/adr/0045-increment-bundles-add-and-remove-analyses-under-one-store-id.md)
(amendment of 17 Dec 2026): a served `release_id` names one content for good,
and reuse needs positive evidence.

Every fixture is synthetic, in its own temporary directory under `TMPDIR`. Fake
Stores are directories whose `info.json` a stubbed `opengwasdb info` reports.
Its fingerprint, like the engine's, sees file sizes and not bytes, so a
same-size change is invisible to it. `--content-digest` and the producer
receipt are the interfaces opengwas/opengwasdb#596 is asked for: the stub
refuses the flag, as today's engine does, unless a test turns on a synthetic
engine that offers them. No engine runs.

## Seams and what each catches

1. **`plan`**: first identities unchanged; `release_revision: N` gives
   `<id>-rN` and `<id>-rN-completed`; a bad revision, or a recipe option that
   would pass a second `--release-id`, is refused.
2. **`register_release`, agreement**: a candidate reporting another
   `release_id` or Store id, a record that ran with two `--release-id`s, no
   fingerprint, or a Hybrid Dense Component that disagrees is not published.
3. **`register_release`, collision**: any served id refuses, including the
   registered record's, an archived record's, an archived Store's own, a
   rewrite's or an Increment's recorded id, and an unchanged-content forced
   republish. An archive without its record refuses. A candidate record served
   nothing; a completion follows its own build phase.
4. **`complete_publication`**: recovery publishes an untouched staged Store,
   and keeps a substituted one (another id, or same id and other size) and its
   marker. A marker without an identity is left for an operator.
5. **Hybrid completion**: no engine is reviewed, so unknown, old and current
   engines all refuse, and today's engine (no content digest) refuses even
   when reviewed. With a synthetic #596 engine, a compatible completion and a
   newer validator publish; another rule, engine or argv, a missing start or
   receipt, a substituted output, changed source bytes and a wrong lineage
   refuse.
6. **Preflight and start**: a stale staged completion, a failed register
   listing its record, or a register listing another record of that name
   refuses; a forced run and verified output pass; an Observed-Only release is
   not affected; `execute_step` refuses to start, keeping the staged Store.
7. **Dense resume**: unchanged inputs resume; changed bytes, or a start that
   could not name its inputs, refuse without deleting or suggesting force. A
   file input is named by its bytes, not its name or time.
8. **Pinned lookup from the catalogue**: the Analysis Catalog is built, its
   `stores.release_id` read, and `release_identity.resolve` follows it through
   a cutover, an unpublished retry, an in-place addition (live and archived)
   and an ambiguous pin. A refused publication leaves other Stores' rows.

`tests/post-additions` and `tests/publish-rewrite` hold the addition's
identity check and the rewrite's archived-collision check. Each guard was
proved by mutation (`resume-17/identity627-logs/fix1-mutations.log` in the
orchestrate run).
