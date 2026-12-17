A rebuild can no longer publish changed content under a `release_id` the Store has already served (#627, ADR 0045 amendment of 17 Dec 2026). `ogstores.release_identity` now allocates every `--release-id` that `plan` passes. A Build Recipe that rebuilds a served release declares `release_revision: N` (N ≥ 2), and its Stores take `<id>-rN` and `<id>-rN-completed`. Recipes without the key keep their identities, so existing records, checkpoints and pins still match.

Before anything is replaced, `register` refuses a staged Store whose `release_id` appears in the registered Validation Record or in an archived one under `replaced/<UTC>/`, and names the next free revision. A forced rebuild passes under its old identity only when `opengwasdb info --fingerprint` shows the live release's content unchanged.

The Validation Record now records `observed.release_id`.

Output from a Store-producing step is no longer reused or published when its record names no exact engine commit, or names one in `SUPERSEDED_PRODUCERS`. That list holds `45ea0397`, whose completions used `sample_size` as the reference N. The release preflight (`run.refuse_superseded_outputs`), `register` and the resume of a `complete-dense` checkpoint all enforce this. A forced run rebuilds such output. Ordinary retries, and a validate re-run by a newer engine, are unaffected.

`release_identity.resolve` returns the live or archived Store that a pinned `(store_id, release_id)` names, and refuses when the pin is missing or ambiguous.

The Analysis Catalog's `stores` table gains a trailing `release_id` column: the release the Validation Record served. A record written before #627 implies it, and it is `NULL` when the record served nothing. A reader pinned to a catalog version can now tell that release apart from a later one.
