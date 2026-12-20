# Release identity test suite

Tests for `ogstores.release_identity` (#627), under the ruling recorded in
[ADR 0045](../../docs/adr/0045-increment-bundles-add-and-remove-analyses-under-one-store-id.md)
(amendment of 17 Dec 2026): a served `release_id` names one content for good,
and reuse needs positive evidence.

Every fixture is synthetic, in its own temporary directory under `TMPDIR`. Fake
Stores are directories whose `info.json` a stubbed `opengwasdb info` reports.
Its fingerprint, like the engine's, sees file sizes and not bytes, so a
same-size change is invisible to it. `--content-digest` is the opt-in digest
of every byte paired with #627 in the engine (#579): the stub answers it in its
contract's form (`opengwasdb-store-content-sha256-v1`), as the locked engine
does, unless a test turns on an older engine without it, when it refuses the
flag. The Hybrid completion sequence runs
through `run.execute_step` under a fake `opengwasdb` on PATH; no real engine
runs.

## Seams and what each catches

1. **`plan`**: first identities unchanged; `release_revision: N` gives
   `<id>-rN` and `<id>-rN-completed`; a bad revision, or a recipe option that
   would pass a second `--release-id`, is refused.
2. **`register_release`, agreement**: a candidate reporting another
   `release_id` or Store id, a record that ran with two `--release-id`s, no
   fingerprint, or a Hybrid Dense Component that disagrees is not published.
3. **`register_release`, collision**: any served id refuses, including the
   registered record's, an archived record's, an archived Store's own, a
   rewrite's or an Increment's recorded id, the live Store's own id when the
   registry's record is missing or a candidate's, and an unchanged-content
   forced republish. An archive without its record, and a live Store that
   cannot report its id, refuse. Under `--stage`, an id the synthetic serving
   deployment archived or serves is refused at staged registration and by
   `require_unclaimed`, which every explicit publication route calls, and a
   serving history that cannot be read refuses. A candidate record served
   nothing; a completion follows its own build phase.
4. **`complete_publication`**: recovery publishes an untouched staged Store,
   and keeps a substituted one (another id, or same id and other size) and its
   marker. A marker without an identity is left for an operator. A forced
   rebuild stopped just after its rename (`store-published`, through the real
   fault boundaries) while another Store publishes and the catalogue is
   rebuilt: the old pin fails clearly meanwhile; manual recovery of that Store
   alone reverifies the live Store, publishes it, leaves the other Store's
   record and row, and the catalogue moves forward with the old pin on the
   archive; a live Store substituted after the rename is not recorded, and the
   marker, set-aside Store and registry stay as they were. A corrected
   rebuild's marker binds the engine's digest of every byte, so a same-size
   change after the rename is refused too; without the digest a corrected
   rebuild is not published. An interrupted correction is left, marker and
   snapshot, by the next run's recovery and by a failed run's settlement;
   `release <ID> --recover-publication` finishes it, for that Store only,
   and still refuses changed bytes. Staged, every route that meets the
   correction's marker on its way (`publish-increment` as it starts,
   `complete_publication`, `finish_publication`, the completion's first step)
   refuses with the command named and changes nothing; the build phase's
   marker is finished only under the run stamp that wrote it. The operator
   finishes it before or after the rename; an id the synthetic serving
   deployment published meanwhile stops that recovery at either point, with
   everything kept. An ordinary marker is still finished on the way. A gated
   completion's same-size byte substitution after the rename refuses the same
   way, and recovers once the evidenced bytes are back.
5. **Reviewed producer and binding**: the review receipt
   (`docs/data/reviewed-producers.json`) names one engine for the reference-N
   rule, the one `pixi.lock` names today, with public evidence and no local
   path; the tests read its commit from it and never write it (#253).
   45ea0397, 2c068160, 6d105a51, a future lock's commit, an abbreviation, an
   upper-case spelling and another rule are refused, whatever the lock names.
   A receipt that is missing, not JSON, of another schema, or holding a
   review with a key added or missing, an empty statement, no evidence or an
   abbreviated commit names no engine;
   `bind_evidence` binds `complete-hybrid` and every later step of its phase,
   and nothing in a Dense completion or an Observed-Only build.
6. **`execute_step`, the completion sequence**: a reviewed engine records its
   receipt (rule, engine, planned and executed argv, inputs, output digest)
   and each later step what it received and left; it publishes, binds the
   marker to the digest, takes a newer validator, and is retried after an
   interruption. An old, unknown or unidentified engine, or a
   reviewed one without the digest never starts, keeping an older staged
   Store; an input changed during the run fails the step, keeping its output;
   a later step does not start on a Store it cannot digest, or without an
   LD Store it reads, and fails when one changes while it runs. A missing
   LD panel never starts the completion. A fresh start reads each input
   once before its engine runs. Stopped after its engine exited (its
   checkpoint gone, no step record), the output is reused only on the
   verified receipt (`verified`) the step writes to its start record once
   its checks pass after the exit, before its success record: the receipt
   survives the success record until the next gated step, Snakemake's
   acknowledgement, and with the success record removed as Snakemake
   removes a failed job's output, the retry records the receipt's output
   without running the engine again or reading its inputs twice. An output
   rejected because the panel was replaced while the engine ran
   (`FAKE_REPLACE_PANEL`) gets no receipt, and once the panel is put back
   the retry sets it aside, kept, and runs the engine again under the same
   release id; so does a stop while verifying, before the receipt is
   written, or an `exited` entry from before receipts. A staged Store
   changed after verification, a receipt that does not bind its checks
   (exit, checkpoint, engine, rule, argv, inputs, output), another plan,
   engine (even another reviewed one) or input content, or a staged Store
   no start record explains, is refused with everything kept. Stopped
   between committing its destination and removing its checkpoint (the fake
   engine's `FAKE_STOP_BEFORE_CLEANUP`, `FAKE_STOP_PARTWAY_CLEANUP`, which
   leaves `build_params.json` and a block but not `panel-read-version`, and
   `FAKE_STOP_MID_CLEANUP`), a verified retry sets both aside, kept, and
   starts again under the same release id, moving the checkpoint first, so
   a retry stopped between the two moves starts again rather than resuming
   it; another plan, engine, input
   content or no start record refuses before anything moves. A checkpoint
   alone resumes as before, and one missing its attestation is refused by
   the engine and kept. A retry reads its inputs once. The start record
   holds the unfinished attempt however much of it is left: stopped before
   its engine launched, once a retry set the staged Store and checkpoint
   aside, or once it set an unverified output aside, the next ordinary
   retry finds neither path and is still refused for a replaced panel,
   another plan or another engine, with the start record and every
   set-aside copy kept; with the panel put back it runs under the same
   release id and publishes. A receipt that does not say plainly its engine
   finished, or an unreadable start record, refuses too. Moving the start
   record aside, a forced run's preflight, or (for a finished attempt, its
   receipt verified) moving its output aside starts afresh on the changed
   panel. A Clumps step killed
   part-way through writing the staged Store in place (`FAKE_INTERRUPT=clump`)
   is refused by the next run's preflight and by register, its bytes kept
   and other Stores untouched; the message names the manual route, and
   moving aside exactly what it names publishes under the same release id
   from the same inputs. The route names every record of the completion
   phase left (with Rho before Clumps, as OGS-00011 runs them, Rho's too)
   and the start record when one is left (a staged Store changed before any
   post step ran), and never a build record; `register` gives the same
   route, for a changed Store and for a broken chain. The preflight drops
   the records its run will write again (`rerun`), so a finished Clumps
   scheduled again is refused before it runs, while an ordinary
   continuation and a completion run again from its kept start record pass.
   A `complete` scheduled again once Rho removed its start record is refused
   before its record would be removed, with the manual route, every record
   kept, by the preflight and a direct run's `onstart`; a kept start record,
   a forced run and a failed record are not. `onstart` spares only the
   releases whose jobs the same run's preflight checked
   (`run.preflighted_schedule`, one digest per release): those are not
   scanned again, even when another release's jobs changed, which alone is
   checked; a Clumps added since is refused before it runs, a changed
   schedule still evidenced passes, and another run's hand-off, none, one
   too long to pass, or a direct run is checked; a release the run forces
   is exempt.
7. **`register_release`, every stage**: a record without evidence; a
   receipt naming another rule, engine, planned or executed argv, inputs or
   input path, digest algorithm or a malformed digest; an unreviewed engine
   in the record; changed source, LD panel, exclusion file or LD Store bytes at the same
   path (here and in the preflight); a same-size
   substitution the fingerprint cannot see; bytes changed between two steps;
   and stale later records from before a retry all refuse.
8. **The superseded completion (the OGS-00011 case)**: a successful
   `complete` record of engine 45ea0397, with no evidence, and its staged
   output are refused at the preflight and at register, naming the engine,
   and kept; a newer validator changes nothing. A record that does not say
   plainly whether it succeeded (`success: 1`, a boolean or missing exit
   code) refuses there too, for a reviewed run's later step as well; a
   record that says it failed leaves the retry to run that step again.
9. **`prepare_release_run` and `complete_publication`**: a staged Store that
   is no longer the evidenced one refuses before reuse, whatever a register
   record lists; an evidenced one, a forced rebuild, a published completion
   and an Observed-Only release pass; recovery refuses a same-size byte
   substitution and keeps the marker.
10. **Dense resume**: with the digest, unchanged inputs resume and changed
   ones refuse without suggesting force; under today's engine a Dense
   completion resumes, and so does a start record from before #627; a Store
   input read at the start must still be read. **Hybrid resume**: the stub
   engine checkpoints as a 0.4.0 writer and refuses a fresh start while its
   checkpoint stands; an interrupted completion resumes with
   `complete-hybrid-resume` through `run.execute_step`, publishes, and takes
   a newer validator after it. Changed inputs, another plan, a missing start
   record, and 45ea0397 (as the starter or as the engine now) refuse, keep
   the checkpoint and never mention force.
11. **Planned inputs**: a Hybrid completion names the LD panel its
    `--ld-panel` passes, either spelling, and is not planned without one,
    and a declared `--not-imputed` file, passed at most once, whether it
    completes its own Store or is a two-id child's; a
    post step names each LD Store it is given, and only CPRA recipes are
    scheduled on them; a Dense completion's inputs are unchanged.
12. **The workflow itself** runs in the `workflow` suite
    (`tests/workflow/test_workflow.py`, `TestTheWorkflowBindsTheSequence`),
    on these fixtures: the real Snakefile takes about 30 s, so it runs on
    the release-stack runner, not here. A direct `snakemake` run refuses a
    stale candidate before any job consumes it, and a forced rerun of
    `complete` over that candidate is refused, its start record naming the
    panel it read, until it is moved aside. `TestTheWorkflowKeepsAnInterruptedClump`
    kills a Clumps job part-way; the next run refuses before any job, keeping
    its bytes, and the manual route publishes. `TestTheEntryPointKeepsAClumpAfterRho`
    runs Rho then Clumps through `pixi run release`'s entry point, kills the
    stack once Clumps' record is written and before Snakemake acknowledged it,
    and retries with `--rerun-incomplete`: the preflight refuses before Clumps
    runs again, and moving aside exactly what it names registers the same
    pinned release id from the same inputs. `TestTheEntryPointRunsOnlyTheScheduleItChecked`
    fails validation after Clumps, then touches the LD Store while the retry
    is paused after its preflight (`snapshots-taken`): `onstart` refuses
    before Clumps runs again, every byte and record kept, while the same
    retry left alone publishes without `onstart` checking again.
    `TestARescheduledCompletionKeepsItsOnlyReceipt` touches a two-id Hybrid
    child's dbSNP directory after Rho removed its start record: the release
    route's `onstart` and preflight and a direct run's `onstart` refuse
    before Snakemake would remove `complete.json`, every record and byte
    kept, and moving aside what the refusal names publishes the child.
13. **Input digests**: a file is named by its bytes; a directory by every
    path and byte, unambiguously; links, special files and unreadable
    directories refuse; a Store digest not in the engine's form refuses.
14. **Pinned lookup from the catalogue**: the Analysis Catalog is built, its
   `stores.release_id` read, and `release_identity.read_pinned` follows it
   through a cutover, an unpublished retry, an in-place addition (live and
   archived) and an ambiguous pin. A refused publication leaves other Stores'
   rows. With real `flock`s on temporary roots, the read holds its Store's
   release lock shared until it ends: a run holding it, in this process or
   another, refuses the read; the read refuses a run of that Store; readers
   share it; another Store is not held; an unresolved pin or a failing reader
   lets the Store go; a pending marker or `.backup` refuses; a Store moved
   during the read by a route without the lock is refused when it ends. A
   register job run directly takes the lock exclusively, so a reader refuses
   it and it refuses a reader; under the entry point it rests on the run's
   lock, refusing when none is held, and never takes it a second time. The
   Snakefile case holds a pinned read across a direct `completion-register`,
   which then publishes nothing.

`tests/post-additions` and `tests/publish-rewrite` hold the addition's
identity check and the rewrite's archived-collision check. `TestAStagedAddition`
publishes and recovers a staged Rho addition under the id serving served,
and refuses one whose marker lacks the addition's evidence or whose staged
content changed. `tests/increments/test_increment_publication.py` replays an
interrupted staged Increment after serving archived its id, or archived a
Store with no record yet: refused, with nothing moved. Each guard was
proved by mutation (`resume-17/identity627-logs/fix1-mutations.log` and
`resume-17/identity627-logs/paired/mutations.log` in the orchestrate run).
