# LD Store Registry

The specification of the LD Store Registry's records, their writer and the
index generated from them (#536, epic #496). The decision behind it is
[ADR 0042](../adr/0042-ld-store-registry.md); the words are
[CONTEXT.md](../../CONTEXT.md)'s. This file is the contract.

The registry is the package `src/ld_registry/`. It imports from `ogstores`
(`store_info.run_engine_json` and `store_size.store_size_on_disk`); nothing in
`ogstores` imports it (`tests/packaging/test_boundary.py`). It looks inside an
LD Store only through the engine's command line, `opengwasdb ld info`
(ADR 0023), and the index never looks at one.

## Where things are

```text
stores/ld/OGL-00001/record.yaml   one LD Store record per LD Store
ld-resources.tsv                  generated: one row per record
STORES.md                         generated: its "LD resources" section
```

- **An id** is `OGL-` and five digits, assigned once, in order, and never
  reused (ADR 0022's rule for `OGS-`). It is the record's directory name.
  The one exception is ADR 0042's amendment of 8 December 2026 (#552, #576):
  nothing had been released, so the sorted-form references left and the CPRA
  references were renumbered from OGL-00001. OGL-00001 to OGL-00005 are the
  five one-Store CPRA Genotype Stores (EUR, AFR, AMR, EAS, SAS), OGL-00006 the
  Pan-UKB EUR CPRA LD Store, OGL-00007 to OGL-00011 the CPRA-native completion
  panels (EUR composite, AFR, EAS, SAS, AMR), and OGL-00012 the HGDP+1kGP EUR
  calibration panel (below). OGL-00013 and OGL-00014 are the AFR and EAS completion
  panels on Pan-UKB LD (#628), OGL-00015 and OGL-00016 the AMR and SAS ones
  (opengwasdb#516). The next id is OGL-00017. Where this spec names
  **a former id** (the former OGL-00012, say), it means the sorted-form record
  that held it before that date, as `git log` shows it, not today's.
- **`stores/ld/` holds only `OGL-NNNNN/` directories**, each holding its
  `record.yaml`. Anything else there, a file, a symbolic link or a directory
  not named by an id, is an error that names it.
- **A record** is a YAML mapping, `stores/ld/<ld_id>/record.yaml`. A record that
  is a symbolic link is an error.
- **`ld-resources.tsv`** sits at the repository root beside `stores.tsv`.

## The record

A record is written only from an existing Store's provenance. Each field has
one writer. A **person** writes what the Store cannot know; the **writer**
(`python3 -m ld_registry write`) writes what it reads from the Store. The
writer never changes a field a person wrote, and a person never edits a field
the writer owns.

| field | written by | required | value |
|---|---|---|---|
| `ld_id` | person | yes | the record's id, equal to its directory's name |
| `kind` | writer | yes | `ld_store` or `genotype_store`, inferred from the provenance; below |
| `label` | person | yes | a display name; nothing resolves a record by it |
| `status` | person | yes | one of the statuses below |
| `default` | person | no | `true` on the one `served` record that is its ancestry's default; absent otherwise. Only `true` is valid, `served` is the only status that may carry it, and at most one `served` record per `provenance.ancestry` may (#537; it feeds ogdb-api#195) |
| `licence` | person | yes | the data's licence, never empty. `to confirm` is valid, and is shown as written, while a licence is undecided. An imported matrix's must be its description's (below) |
| `access_posture` | person | yes | who may read the Store: `public`, `controlled` or `embargoed`, the vocabulary of a Store Release's `release.yaml` (`manifest_generation.release_config.ACCESS_POSTURES`). Never defaulted (#552) |
| `used_for` | person | yes | what the Store is used for |
| `issue` | person | no | the issue that built it, such as `ogld#7` |
| `notes` | person | no | anything else a reader needs |
| `unrecorded_targets` | person | no | targets of the Store's links that no record describes, each a `path` (absolute) and its `reason`; see the index's links check |
| `chromosomes` | writer | no | the chromosomes the Store holds, each one of `1`..`22`, `X`, `Y`, `MT`. The writer reads a CPRA matrix import's `source.description.far_bp_by_chromosome`, a Genotype Store's filesets, or the legacy fallback of the autosomes and `variant_filters.ploidy.chromosomes`. Absence means all autosomes. Its non-autosomes must equal `provenance.ploidy.chromosomes`. A Store holding `Y` or `MT` must carry that chromosome's conversion hashes (below). |
| `rebuild` | the build (through the writer's `--rebuild`), or a person for a Store built before the registry | yes | how the Store is rebuilt; below |
| `location` | writer | yes | the Store's absolute path, as the writer was given it; a served Store's is `/data/opengwasdb/ld-stores/<ld_id>/<label>.store` (below) |
| `provenance` | writer | yes | the Store's own provenance; below |
| `provenance_sha256` | writer | yes | the sha256, in lower-case hex, of the provenance as `opengwasdb ld info` prints it, in canonical form: `json.dumps(info, sort_keys=True, separators=(",", ":"))`, encoded as UTF-8 |
| `engine_provenance_sha256` | writer | a 0.3.0 Store | the Store's own digest, as the engine computes it (opengwasdb ADR 0106 §4, `opengwasdb.ld.format.provenance.provenance_sha256`): the same canonical JSON with `ensure_ascii=False`, so a non-ASCII character is hashed as itself rather than escaped. It is the digest a panel's `cpra_panel.sources`, a Clumps `ld_stores` entry and a recipe's pin name the Store by. It differs from `provenance_sha256` wherever the provenance holds a non-ASCII character as text (a Genotype Store's description holds `§`), and equals it otherwise. Required of a record whose `provenance.format_version` is 0.3.0; older records predate it (#576) |
| `measured.store_bytes` | writer | yes | the bytes of every regular file under `location`, from an `lstat` of each (`ogstores.store_size.store_size_on_disk`). No link is followed, to a file or a directory, so an overlay's bytes are its own files alone; an unreadable directory is an error, never skipped. A Genotype Store's is its sidecar alone |
| `measured.links` | writer | no | every symbolic link under `location`, by its path in the Store (such as `near` or `variants/x`), and its target with every link resolved (an absolute path). The walk follows no link (`ogstores.store_size.walk_no_follow`, the walk `store_bytes` takes); a dangling link is refused, and an unreadable directory is an error, never skipped. Written when the Store has any; such a Store is an overlay |
| `measured.genotype_bytes` | writer | a Genotype Store | the bytes of the pgen, psam and pvar files its provenance pins, from a stat of each; below. An LD Store has none |

Any other key is an error, so a misspelt field is refused rather than ignored.

**Checksums.** The record carries the digest of the Store's provenance, not of
its files (owner, 25 November 2026, in the review of #536). The integrity of
the Store's files is `opengwasdb ld validate`'s job.

### `kind` and a Genotype Store

`opengwasdb ld info` prints no kind, so the writer infers it from the
provenance (genotype-store.md, "Container and shared data"): a Genotype
Store's provenance carries `filesets`, `inputs` and `arrays`, and no LD Store's
carries any of the three. A provenance with all three is a `genotype_store`,
one with none is an `ld_store`, and one with any but not all is neither kind,
and the writer refuses it.

A Genotype Store's `location` is its sidecar; the genotypes live in the pgen,
psam and pvar files that `filesets` pins, each with a path relative to the
sidecar and a recorded size. The writer stats each one, resolved against
`location`, and `measured.genotype_bytes` is their sum. A pin that is
malformed (a missing pgen, psam or pvar, or a pin without `path` or `size`), is
absolute, does not resolve, or whose size is not the pin's, is refused, naming
the fileset and pin.

The index requires `measured.genotype_bytes` of a `genotype_store` record, and
refuses it on any other kind, naming the record and the field.

### `rebuild`

What rebuilds the Store, so it can be rebuilt from the record (#541). It is
written by the build that made the Store, through the writer's `--rebuild`
option, or, for a Store built before the registry, by a person from what
actually built it. It is not a Release Bundle's Build Recipe.

| field | value |
|---|---|
| `repository` | the repository the commands run in, such as `opengwas/ogld` |
| `version` | the version of that repository they run at. One the recipe writes names a commit, as `git describe` does: it refuses a checkout with uncommitted changes or untracked files. A person writing it for a Store built before the registry names every release that ran, and what each did, when more than one did, as OGL-00012's does |
| `script` | the script the commands run, relative to the repository; for a build run through the engine's command line, the subcommand, such as `opengwasdb ld build --genotypes` |
| `commands` | the commands, in order, as run from the repository's root |
| `inputs` | optional: the pinned inputs, keyed as the engine names them and recorded with an absolute `path` and a lower-case hex `sha256`. An import records `metadata`, `variants`, `chain` and either `fasta` or `byte_genome`. The writer pins each hash from the Store's own `source.sha256` and checks the path against the command. The engine's `byte_genome` key maps to `--byte-genome`. |

The first four are required. `commands` holds only commands that can be run; a step
known only as prose, such as one reconstructed for a Store built before the
registry, goes in the record's `notes`, naming its source.

**A runnable `rebuild`** is one whose every command is the engine's:
`opengwasdb ld build`, `opengwasdb ld import` or `opengwasdb ld validate`,
after an optional `pixi run -e <environment>`, with exactly one build or
import, of the record's `location`. `ogld <subcommand>`, the engine's former name, is read as
`opengwasdb ld <subcommand>` and runs at the engine the lock pins. A command
holds no shell syntax (`&&`, `;`, `|`, a redirection): each runs as one argv.
The former OGL-00006's `rebuild` (the sorted-form Partner Rows reference) runs `ogld derive-partners`, so it is a record of what
built the Store, and not runnable.
The former OGL-00001 to OGL-00005's (the sorted-form HGDP+1kGP LD Stores) runs `scripts/build_hgdp1kgp.py`, and is not runnable
either; but the obstacle to rebuilding them is the engine. They were built at
ogld 0.0.1.dev292 without Partner Rows (their provenance has no `t_partner`),
and the engine the lock pins requires `--t-partner`, so no build today makes
an LD Store equal to them; their records' `notes` said so. The former OGL-00007 to
OGL-00011's `rebuild` (the 0.1.0 Genotype Stores) was runnable, and OGL-00001 to
OGL-00005's, the CPRA Genotype Stores', is. OGL-00006's runs
`opengwasdb ld convert-legacy`, so it is a record of what made the Store, and not runnable. A Genotype Store's rebuild copies its staged
inputs from the original's directory, so it needs that directory to exist;
their `notes` say so too.

The former OGL-00012's `rebuild` (the sorted-form Pan-UKB EUR import) was runnable too (#542): #10's own `ogld import` and
`ogld validate`, which run as `opengwasdb ld import` and `validate` by the
rule above, with its four inputs and their digests. Its `repository`,
`opengwas/ogld`, and `version` are what made it: the import ran at 0.8.0
until chr15 was refused (ogld#102), and the same command, resumed at 0.8.1,
re-planned chr15, closed chr15 to chr22, joined and validated, so `version`
names both releases and what each did. One thing differs from what ran: #10
wrote the Store in scratch and moved it to its `location` on the same
filesystem, so the commands name the `location` and a work directory beside it
(`<dir>/work`, which never existed), which a rebuild moves with the Store. Its
`notes` say so, and give the run's logs and where the variant table came from.

### `provenance`

Copied from `opengwasdb ld info <location>`'s JSON. A record indexes the
provenance and carries its digest; it does not copy all of it, so the source
checksums, the variant filters and the PC checks stay in the Store.

| field | from `ld info` |
|---|---|
| `source_kind` | `source.kind` |
| `source_description` | `source.description`; for an imported matrix, the object below |
| `source_panel` | `panel.id` |
| `ancestry` | `panel.ancestry` |
| `n` | `panel.n` |
| `k` | `adjustment.k` |
| `reference_assembly` | `reference_assembly` |
| `format_version` | `format_version` |
| `r_scale` | `encoding.r_scale` |
| `near_bp`, `far_bp`, `t_far` | the same names |
| `t_partner` | `t_partner`, when the Store records one |
| `n_variants` | `n_variants` |
| `counts` | `counts`, as the engine records it (optional) |
| `variants_dropped` | `variants_dropped`: the variants dropped, per loss class, as the engine records it (optional) |
| `cpra_normal_form` | the engine's `cpra_normal_form`, when present, including `sequence.assembly` and `sequence.digest` (the Byte Genome's) |
| `chromosome_n` | each chromosome's own n, from `chromosomes.<c>.n` of a 0.3.0 Genotype Store (ADR 0113); required of one, absent from older Stores |
| `software` | `software`, as the engine records it; `software.ogld` is required |
| `created_at` | `build.created_at`, an ISO 8601 date and time in UTC, such as `2026-11-13T04:27:31Z` |
| `wall_seconds` | `build.wall_seconds` |

Every field but `t_partner`, `counts`, `variants_dropped`, `cpra_normal_form` and `chromosome_n` is required. A
required one `ld info` does not print is refused by the writer, never written
as empty.

**An imported matrix** (`source_kind: ld_matrix`, `ogld import`) prints its
`source.description` as a JSON object in text (ogld's build-inputs.md §12,
"Published LD import inputs"). The writer records it as that object; one that
is not a JSON object is refused. The kind fixes the shape: an `ld_matrix`
record's `source_description` must be this object, and any other kind's must
be text; a record of the wrong shape is refused, naming the field. Its fields:

| field | required | value |
|---|---|---|
| `url` | yes | the published matrix |
| `licence` | yes | the source's licence |
| `producer_commit` | yes | the producer's commit |
| `transformation` | yes | how covariance became r |
| `liftover_chain` | yes | the chain that lifted it to `reference_assembly` |
| `qc` | yes | the published QC, which the import does not reapply |
| `far_bp_by_chromosome` | yes | each chromosome's radius after liftover; `far_bp` is their minimum |
| `far_target_bp`, `displaced_cap` | no | the import's radius target and displaced-segment cap |
| `displaced_by_chromosome` | no | the variants each chromosome's displaced segments lost |
| `joined_onto` | no | the donor's `chromosomes` and `provenance_sha256`, as recorded by the engine |
| `converted_from` | no | a converted Store's donor (`opengwasdb ld convert-legacy`, opengwasdb#532): its `path` (absolute), `format_version`, `far_bp` and `provenance_sha256`, and optionally its per-chromosome `bindings_sha256`, as recorded by the engine |
| `donor_rows_only` | no | a conversion that kept only the donor's rows: the `cpra_sha256` of the rows it excluded, how many (`rows_excluded`), and the `ruling` that decided it |
| `frequency` | no | the source's frequency basis (Pan-UKB, 0.3.0): its `basis`, `n`, `url` and `commit` |

A conversion's per-chromosome ledger, `conversion` (each chromosome's parts,
rows, crossings and losses), is not copied: it stays in the Store, as
`source.sha256` does, and the provenance digests cover it
(`ld_registry.provenance.STORE_ONLY_DESCRIPTION`).

The engine can add a suffix for the imported chromosomes when a joined import
uses a different chain or planning limits, for example `liftover_chain:X`.
The registry preserves those qualified `liftover_chain`, `far_target_bp` and
`displaced_cap` fields and refuses unrecognised fields.

**An import's licence is its source's.** For `source_kind: ld_matrix`, the
record's `licence` must equal `provenance.source_description.licence`;
otherwise the record is refused, naming both values.

`provenance.ploidy` is `variant_filters.ploidy` from `opengwasdb ld info`, written when the Store holds X, Y or MT (opengwasdb#519, ADR 0109): the non-autosomes built (`chromosomes`), the sexes counted, the male X coding, and, for Y and MT, `conversions`, each fileset's (`chrY.pgen`, `chrMT.pgen`) conversion record with its `keep_sha256` and `samples_sha256`. A record whose `chromosomes` holds `Y` or `MT` is invalid without that chromosome's two hashes, each a sha256 in lower-case hex.

### Status

| status | meaning |
|---|---|
| `served` | the Data API serves it |
| `built` | built and checked, not yet served |
| `retiring` | still served; its retirement is decided and waits on what the record's notes name |
| `reference` | not served; kept to check other Stores' answers against |
| `retired` | neither served nor kept |

`ld_registry.record.STATUS_MEANINGS` holds this table, in `STATUSES`' order, for a reader who sees a status (og-dev-hub's Stores page).

A Store still building has no record: its provenance does not exist yet.

## Where a Store is kept

A served LD Store or Genotype Store is kept at
`/data/opengwasdb/ld-stores/<ld_id>/<label>.store`, as a Store Release is kept
under its `OGS-` id, and `ld-stores/by-label/<label>` is a relative link to its
directory. A Genotype Store's `pgen/` and `inputs/` are beside it there.

A Store renamed by a person keeps a relative link at the name it had. Published
Step Records and Build Recipes name an LD Store by its path, and a recipe
given another path plans its `clump` step again (`ogstores.post_additions`), so
a recipe takes the new path when its Store is next built, and not before. The
writer refuses a record whose `location` changed: a person edits `location` and
the paths `rebuild.commands` build and validate, and a rewrite at the new
location then confirms that nothing else differs.

## The writer

```text
pixi run -e dev python3 -m ld_registry write <ld_id> <location> [--ld-root stores/ld]
```

- It runs `opengwasdb ld info <location>` and writes the writer's fields into
  `stores/ld/<ld_id>/record.yaml`, creating it if it does not exist. Every other
  field is kept as written. Comments are not kept: the writer writes its own
  header. It stages the record in an exclusively created temporary file in
  the resolved record directory and replaces the record atomically.
- **A published Store never changes, so a rewrite must find the same Store.**
  Once a record holds a Store's provenance, the writer refuses a Store whose
  `kind`, `location`, any `provenance` field or `provenance_sha256` differs
  from the record's, naming the record and each field. Such a Store is another
  Store, and it needs a record of its own. A refused write changes nothing.
- **A writer value that breaks the spec is refused the same way**, naming the
  record and the field, before anything is written: a malformed value from
  `ld info`, such as a `created_at` that is not a UTC time, leaves no record,
  or leaves the existing one byte for byte as it was. The Store's provenance
  never changes, so no rewrite could mend it.
- **A Store's links never change either.** A rewrite whose `measured.links`
  differ from the record's, a link added, removed or retargeted, is refused,
  naming each `measured.links.<path>`.
- `measured.store_bytes` may change on a rewrite; the writer prints the old and
  new values when they differ.
- **A field the spec has added since a record was written** is filled in on a
  rewrite when the record's `provenance_sha256` is the Store's: the same
  digest is the same provenance, so the new field is no contradiction. Under
  another digest it is one, and the rewrite is refused as above. The same
  holds for `measured.links`: a record written before links were measured,
  one whose `measured` has no `links`, gains them on a refresh under the same
  digest. Because a record without links holds no `links` either, a link that
  appears in such a Store is recorded on a refresh, not refused; once a
  record holds `links`, a changed link is refused.
- **`--rebuild <file>`** gives the record its `rebuild`, a YAML mapping, as
  the build that made the Store writes it. It is validated with the writer's
  fields, and refused the same way, naming each `rebuild.*` field, when one is
  missing or malformed. A record that already holds a `rebuild` keeps it: a
  different one is refused, naming each field that differs, so a rewrite
  never changes it silently. Without the option, a `rebuild` a person wrote is
  kept.
- **The writer pins `rebuild.inputs` from the Store (#542).** It reads the
  Store's `source.sha256` through `opengwasdb ld info` and
  `provenance.source_sha256`, the one reader of that field, which the recipe's
  check of a Genotype Store's staged copies also uses. For each
  input of the `rebuild`, given or kept, it writes `sha256` as the digest the
  Store holds of `<name>`; a digest already written must be that one. An input
  the Store holds no digest of, or whose digest differs, is refused, naming
  `rebuild.inputs.<name>.sha256`. Each `path` must be the one value the
  commands give `--<name>` (`--<name> <path>` or `--<name>=<path>`); a path
  they give another value, or never read, is refused, naming
  `rebuild.inputs.<name>.path`. Each refusal comes before anything is written.
- For a joined import, the writer prefers an input hash qualified by the
  imported chromosomes, such as `source.sha256.variants:X`, when the engine
  records one. It matches the chromosome set regardless of order, preserves
  qualifiers inherited from earlier joins, and refuses ambiguous or malformed
  current qualifiers or digests. The unqualified hash can belong to the donor.
- The CPRA import's `rebuild.inputs.byte_genome.path` is the data file the
  command opens. Its `sha256` is the engine's hash of the adjacent JSON
  sidecar. The sequence digest is copied separately under
  `provenance.cpra_normal_form.sequence.digest`. Genotype build records
  keep `--byte-genome` in their commands and copy the engine's normal form.
  The preview genotype producer records a sequence digest and supplies no
  sidecar hash for the registry to pin.
- It then checks the record and exits 1, naming each field, while the record
  breaks the spec: a new record does so until a person has written its fields.

## The recipe

`tools/ld-stores/ld_stores.py` (`pixi run ld-stores`) builds the HGDP+1kGP
LD Stores and Genotype Stores, through the engine's command line alone
(ADR 0023), and writes their records. It moved here from opengwasdb's
`scripts/ld/build_hgdp1kgp.py build` and ogld#92's `build92.sh` (#541). The
plink2 conversion that makes its inputs stays in opengwasdb
(`build_hgdp1kgp.py convert`, build-inputs §3).

```text
pixi run ld-stores build --kind ld_store|genotype_store --panel AMR --out <dir> --ld-id OGL-NNNNN [--byte-genome <file>]
```

- **Its inputs** are a panel's pgen fileset per chromosome
  (`$OPENGWASDB_LD_PGEN_V2/<PANEL>/chr<N>.{pgen,psam,pvar}`), its keep file
  (`$OPENGWASDB_LD_KEEP/<PANEL>.keep`) and its PC File
  (`$OPENGWASDB_LD_PCS/<PANEL>.eigenvec`), each overridable by a flag.
- **The Byte Genome** is passed to the build and kept in the rebuild command, including for
  main, Y and MT. `opengwasdb ld build` forms every CPRA on one and refuses to run without
  it (opengwasdb#525, ADR 0108 §7), so the tool always passes one: `--byte-genome`, else
  `$OPENGWASDB_LD_BYTE_GENOME`, else the host's
  `/data/opengwasdb/reference/grch38/GRCh38.primary.bytes`. Both the data file and its adjacent
  `<file>.json` must exist. The engine verifies the reference. A build with the pinned engine
  writes LD Store format 0.3.0 and Genotype Store format 0.2.0. A main Store holding X also
  stages its drop record `chrX.x-male-het.json` beside `chrX.pgen`, which the engine refuses an
  X fileset without (opengwasdb#526). See [the R2 runbook](../ld-stores-x-y-mt-runbook.md).
- **Its flags are the Genotype Stores'** (the former OGL-00007 to OGL-00011), from their
  provenance and `build92.sh`: `--k 10 --k-min 5 --r-scale 511 --t-partner
  0.01 --mac-min 20 --info-min none`, the panel id `hgdp1kgp-v2-<PANEL>`, and
  the source and PC source texts their provenance records. The former LD Stores
  OGL-00001 to OGL-00005 shared every flag but `--t-partner`: they were built
  without Partner Rows, which the engine now requires, so an LD Store this
  recipe builds carries Partner Rows at `t_partner` 0.01, unlike them.
  Threads are 16 for an LD Store and 8 for a Genotype Store, as their
  provenance's `build.threads` records.
- **A Genotype Store's inputs are staged** first, as `build92.sh` did:
  read-only copies, modification times kept, in `<dir>/pgen/` and
  `<dir>/inputs/`, because its sidecar pins them by a path relative to itself.
  Each copy must have the sha256 the panel's published LD Store
  (`$OPENGWASDB_LD_STORES/hgdp1kgp-v2-<PANEL>-k10.store`, or
  `--ld-stores-root`) records of it, read through `opengwasdb ld info`: the
  pgen, psam and pvar files and the keep file in `source.sha256`, as
  `build92.sh` checked them, and the PC File in `adjustment.pc_file.sha256`,
  because an LD Store's `source.sha256` does not hold it. A copy that differs,
  one the LD Store did not read, or a provenance without either field, refuses
  the build before the engine runs. A refusal, or a failed copy, removes
  everything staging made, a partial copy and its directories included, and
  nothing else.
- It runs `opengwasdb ld build <dir>/hgdp1kgp-v2-<PANEL>-k10.store`, then
  `opengwasdb ld validate`, each in `build92.sh`'s environment
  (`OPENBLAS_NUM_THREADS`, `OMP_NUM_THREADS` and `MKL_NUM_THREADS` 1,
  `PYTHONNOUSERSITE` 1, and `TMPDIR` `<dir>/.<store>.tmp`, removed once both
  succeed), then the writer, with `rebuild` set to this repository, the
  commit `git describe` names, and those two commands. A person then writes
  the record's label, status, licence and use.
- It refuses, before running anything, an `--ld-id` that is not `OGL-` and
  five digits, a Store or staged input that exists, a missing input, an id
  whose record already holds a Store, and a checkout with uncommitted changes
  or untracked files. It reads its own command line as the engine does, so an
  input given as `--flag=value` is checked as `--flag value` is.

### The one Genotype Store of an ancestry

A Genotype Store is **one per ancestry** (opengwasdb#538, ADR 0113, superseding the three-Store layout of
ADR 0109 decisions 5 and 14 for Genotype Stores; opengwas/opengwasdb-stores#575): chromosomes 1 to 22, X with its
PARs, Y and MT on one sample axis, the panel's unrelated keep, each chromosome read from its own sample mask. The
build is `ld-stores build --kind genotype_store --panel <P>`, one engine `ld build --genotypes` whose `--pgen` flags
are, in order, `chr1` to `chr22`, `chrX`, `chrY` and `chrMT`. `--store main|Y|MT`, which built the three Stores, is
refused, saying the Store is now one. An LD Store holds the autosomes alone, as before. `--chromosomes 22,Y,MT` builds
a smaller Store of those chromosomes, for a proof; it is not a published Store.

| chromosome | read from | its inputs, staged beside the pgens in `pgen/` |
|---|---|---|
| 1 to 22 | every kept sample | `chr<N>.{pgen,psam,pvar}` |
| X | every kept sample | `chrX.{pgen,psam,pvar}`, whose psam carries every kept sample's sex, and `chrX.x-male-het.json`, the drop record |
| Y | the conversion's Effective Keep (males the rule kept) | `chrY.{pgen,psam,pvar}`, `chrY.conversion.json` and `chrY.keep` |
| MT | the conversion's Effective Keep (samples with a chrM call) | `chrMT.{pgen,psam,pvar}`, `chrMT.conversion.json` and `chrMT.keep` |

- The Store is built in `<dir>/` as `hgdp1kgp-v2-<PANEL>-k10.store`, panel id `hgdp1kgp-v2-<PANEL>`, with its inputs
  staged beside it (`pgen/`, `inputs/`). The one `--keep` is the panel's unrelated keep (`<keep_root>/<PANEL>.keep`);
  the engine reads a Y or MT mask from `<stem>.keep` beside the fileset (ADR 0113 D2), so the recipe passes no keep
  for them.
- **Flags** are today's (`K`, `R_SCALE`, `T_PARTNER`, `MAC_MIN`); the haploid floor is the engine's default and is not
  restated. The engine runs its own PC Check on the autosomes: nothing is borrowed (`--pc-check-from` is for a Store
  of Y alone or MT alone), so there is no build order and no lender.
- **Refusals**, before anything is staged or run: a Y or MT input whose Effective Keep's sha256 is not the
  `provenance.keep_sha256` of its `.conversion.json` (naming both files; one check, `ld_registry.conversion`, which
  the LD panel's block construction calls too), or whose conversion record or Effective Keep is missing; an X drop
  record that is missing; and an X psam with no `SEX` column or a kept sample whose sex is other than 1 or 2 (naming
  the samples).
- **Staged copies.** The autosomes, keep and PC File are checked against the panel's published LD Store's
  `source.sha256`, as before. X, Y and MT are in no LD Store and are not; an Effective Keep is checked against its
  conversion record.
- The record's `chromosomes` and `provenance.ploidy` carry the Store's chromosomes and the conversion hashes;
  `provenance.chromosome_n` carries each chromosome's own n (the engine's `chromosomes.<c>.n`: Y its males, MT the
  samples with a call, the rest the whole axis) and `provenance.cpra_normal_form.sequence.digest` the Byte Genome's
  digest. A record of format 0.3.0 is invalid without both; a record of an older Store, a three-Store main, Y or MT
  one included (`provenance.pc_check_from` naming its lender), carries no `chromosome_n` and is read as it was.

## The import recipe

`tools/ld-stores/ld_stores.py import` (#542) imports a Pan-UKB LD Store
through `opengwasdb ld import` (opengwasdb build-inputs §12), as ogld#10 did by
hand, and writes its record.

```text
pixi run ld-stores import --ancestry EUR --metadata <bm-metadata.json> --variants <variants.tsv.bgz> \
    --chain <hg19ToHg38.over.chain.gz> (--fasta <hg38.fa.gz> | --byte-genome <file>) \
    --work <work> --out <store> [--join-onto <donor>] [--ledger <file>] \
    [--parts <dir>] [--delete-parts] [--download-workers N] [--threads N] (--ld-id OGL-NNNNN | --plan-only)
```

- **`--ancestry`** is EUR alone. The engine's importer reads Pan-UKB EUR (its
  source URL, panel and n are fixed), so every other ancestry is refused,
  naming opengwas/ogld#104, until the importer takes one.
- **Its inputs** are the BlockMatrix metadata, the variant table, the chain
  and one reference. Use `--fasta` with the legacy engine or `--byte-genome`
  with the CPRA engine. The variant table is exported from Pan-UKB's
  `UKBB.<ancestry>.ldadj.variant.ht` with Hail by opengwasdb's
  `scripts/ld/export_panukb_variants.py`; that export stays in opengwasdb,
  input preparation as the plink2 conversion is (owner, 25 November 2026).
- **Its command line** preserves #10's option order and passes the selected
  reference flag. `--ledger`, `--join-onto`, `--parts`, `--delete-parts`,
  `--download-workers` and `--threads` are forwarded when supplied. The
  engine checks the donor's format, sequence digest and join compatibility.
  The donor is read in place, and output and work paths must be disjoint from
  it. A full import also refuses a registry root, record directory or record
  path inside the donor, including paths that reach it through symbolic
  links. It checks these destinations before running and again before writing
  the record.
- **A full import** runs it, then `opengwasdb ld validate` once (at
  `--threads` when given), each in the recipe's environment, then the writer,
  with `rebuild` set to this repository, the commit `git describe` names,
  `script` `opengwasdb ld import`, those two commands, and the four inputs by
  path, the section every recipe writes (`recipe.rebuild_section`); the writer
  pins their digests from the Store, and refuses a Store that holds no digest
  of one before its record is written. It refuses, before running anything,
  what every recipe that writes a record does
  (`recipe.refuse_before_recording`): an `--ld-id` that is not `OGL-` and five
  digits, a Store that exists, a missing input, an id whose record already
  holds a Store, and a dirty checkout. A person then writes the record's label, status, licence and use.
- **`--plan-only`** runs `opengwasdb ld import … --plan-only` alone: the
  engine writes `<work>/plan.json` and each chromosome's lifted table, with no
  network access, and creates no Store. It writes no record. The same command
  without `--plan-only` resumes from that plan. It refuses a Store that exists
  and a missing input first. The engine is probed with
  `opengwasdb ld import --plan-only --help` (`recipe.require_plan_only`): it
  exits 0 when the option exists, and an engine without it answers with its
  CLI's own "No such option" error naming `--plan-only`, which is refused,
  naming the change that adds it; any other failure of the probe is refused
  with its own error, and nothing else is tried. To run against an engine
  other than the lock's, put its `opengwasdb` first on `PATH`.

### Comparing plans

```text
pixi run ld-stores compare-plan <plan.json> <reference.json>
```

It compares an import's plan with a reference plan, both `plan.json` as the
engine writes them, field by field (`ld_registry.compare.plan_differences`):
each chromosome's `parts`, `losses`, `far_bp` and `source_variants`, and any
other key its entry holds; a chromosome one plan lacks; the Store's `far_bp`;
and the identity, its `inputs` (the four digests) included. Every difference is
printed, reference then plan, and every one fails, exiting 1, except
`identity.out`, the output path the plan pins, which differs between runs by
design and is reported as the run's own. A long list, such as a chromosome's
parts, is shown by its length.

**The former OGL-00012's acceptance** (#542) was a plan-only re-plan from its record,
`pixi run ld-stores rebuild OGL-00012 --out <dir> --plan-only` (then), compared with
#10's plan (`/data/opengwasdb/work/orchestrate/ogld-88/results/10/plan-final.json`,
chr15 re-planned at 0.8.1), with no download: the same comparison ogld#102
made. A real re-plan reads about 1.4 GB of inputs and writes about 35 GB of
lifted tables, and needs the owner's approval of its command, host and budget.

## Rebuilding from a record

```text
pixi run ld-stores rebuild OGL-NNNNN --out <dir>
```

It runs the record's runnable `rebuild` with only the output changed: every
argument under the Store's directory (the parent of its `location`) moves to
`<dir>`. The inputs the commands read from inside that directory, a Genotype
Store's staged copies, are copied first, modification times kept, so the new
sidecar pins them as the original does; a `--pgen` brings its psam and pvar.
A record whose commands validate nothing, such as the CPRA Genotype Stores', is
validated once after its build, at the build's threads; one whose commands
validate is not validated again. The commands run in the recipe's environment.
An import's `--work` is an output: it moves with the Store and is never copied.
A recorded `--work` that is not under the Store's directory cannot move with
it, so the record is refused, naming that work directory, rather than
re-planned or rebuilt into the original's. An option is read the same way
whether written `--flag value` or `--flag=value` (`ld_registry.argv`), here
and by the writer's check of `rebuild.inputs`.

A replay copies a Byte Genome staged beside the original Store together with
its JSON sidecar. An explicitly external Byte Genome is read in place with
its sidecar. A replay checks a recorded import's sidecar hash before it
copies inputs or starts the engine. `--join-onto`, `--parts` and
`--pc-check-from` keep their original read-only directories. Y and MT replay
copies each conversion record beside its staged pgen.

With `--plan-only`, a record whose build is an import (the former OGL-00012's) runs that
import alone, rewritten the same way, with `--plan-only`: it writes the plan
and the lifted tables under `<dir>`, and no Store, and nothing is validated or
compared. The engine is probed for the option first, as for `import`.
A record whose build is `opengwasdb ld build` is refused with `--plan-only`.

It refuses an output that exists, an output inside any recorded Store's
`location` or inside a Genotype Store's directory, each compared once every
symbolic link is followed, and a record without a runnable `rebuild`. Every
record under `stores/ld/` that can be read counts, valid or not
(`record.load_records`); while one cannot be read at all, or `stores/ld/` holds
an entry that is no record's directory, the rebuild is refused, naming it,
because that record could name the Store it would write into. It writes
no record: the rebuilt Store is a new Store, and the record and the original
Store are only read.

### The acceptance run

After the rebuild, whose own commands validated it, it compares
`opengwasdb ld info` of the original with that of the rebuilt, field by field
(`ld_registry.compare`). It looks at nothing the command line does not show
(ADR 0023). It fails, exiting 1:

- on a difference in any field but the build's own, a closed list:
  `build.created_at`, `build.wall_seconds`, `build.peak_memory_bytes` (it
  depends on the machine; owner, 25 November 2026), and each
  `software.<key>` version, each only when both sides hold it. A field one
  side lacks fails, whichever it is;
- on a CPRA import's changed chain path, unless it is the exact source and
  destination pair the replay staged, both engine chain digests agree, and
  every other entry in the import description agrees. The comparison reports
  the accepted path change and compares all source digests as usual;
- on changed qualified source digests or description values in a joined CPRA
  import. The comparison validates each qualifier and matches it by chromosome
  set, so `:10,2` and `:2,10` address the same entry. Malformed qualifiers or
  multiple keys for the same entry fail acceptance;
- on a difference beyond a relative tolerance of 1e-9 in the PC Check's
  diagnostic statistics, a closed list (`TOLERATED_SCAN_STATISTICS`): each
  `adjustment.pc_check.scan[*]`'s `ratio`, `rest_null_q99`, `rest_share`,
  `window_null_q99` and `window_share`. They are diagnostics, and their last
  digits depend on the numerical library: the former OGL-00009, built by ogld 0.5.0, and
  its rebuilds by opengwasdb 0.20.0 differ in 77 of them at about 1e-15
  relative (owner, 25 November 2026, after #541's acceptance run). A
  difference within the tolerance is reported as `(within tolerance)`, never
  dropped. Every other field is compared exactly: the scan's `pc` and
  `window`, `pc_check.dropped`, the PCs kept, and every value the Store
  holds;
- when the original's provenance is no longer the one its record's
  `provenance_sha256` names;
- when the rebuilt Store's provenance lacks what an HGDP+1kGP Store records
  (`ld_registry.compare.provenance_problems`, the checks of `ld info` that
  moved here from opengwasdb's `test_hgdp1kgp_stores.py`): `panel.id`
  `hgdp1kgp-v2-<ancestry>` with the Store suffix for a main, Y or MT Genotype
  Store, and `panel.n` equal to its keep file's samples,
  `encoding.r_scale` 511, `n_variants` and `t_far` in range, the build's
  `created_at` (a UTC time), wall time, peak memory and `software.ogld`,
  `adjustment.k_target` 10, `k_min` 5, a `k` between them with as many
  covariates, and the PC Check's `dropped` list; an LD Store also its
  `counts.near_pairs` and its PC Diagnostic. The checks that need the engine's
  internals (every validation rule by name, the autosomes held, the direct
  decoder against zarr) stay in opengwasdb's `ld-acceptance-stores`, which
  takes any LD Store path. An imported matrix (`source.kind` `ld_matrix`,
  such as OGL-00006) is not an HGDP+1kGP Store, and its acceptance is the
  comparison alone (#542).

Every difference, the build's own included, is printed. `pixi run ld-stores
compare <original> <rebuilt> [--keep <file>]` is the same acceptance of two
Stores already built, without a record: the comparison and the provenance
checks, with `panel.n` held to the keep file when one is given.
`tests/ld-stores-acceptance/` validates a Store already rebuilt, apart from its
rebuild, and runs the same checks, skipped wherever `OPENGWASDB_LD_REBUILT_ID`
and `OPENGWASDB_LD_REBUILT_STORE` are not set. A rebuild of a real Store needs
the owner's approval of its command, host and budget.

## The index

`pixi run index` (the Snakefile's `index` rule) runs
`ld_registry.index.generate_ld_index(ld_root, repo_root, resources_root)`, which writes `ld-resources.tsv` and
renders STORES.md's section, then `ogstores.index.generate_index`, which writes
STORES.md with that section after the Store Releases. Each file has one writer.

- It reads the records alone, never a Store.
- A second `default: true` for one ancestry among `served` records is an error naming the later record and the one it duplicates; `default` on a record that is not `served` is an error too.
- A record that breaks the spec, or anything else under `stores/ld/`, stops it
  before anything is written, and the error names the record and the field.
- **Links.** Each of a record's `measured.links` must point under another
  record's `location`, as a whole path, and that record must not be
  `retired`, unless the target lies under a path in the record's
  `unrecorded_targets`. Otherwise the index stops, naming the record, the link
  (`measured.links.<path>`) and the target. So retiring or dropping a Store an
  overlay depends on fails the index instead of breaking the overlay silently.
  Link errors are reported beside the records' own errors, checked against
  the records that are valid.
- CI's `index-ci` runs the same rule and fails on a dirty tree, so a hand edit
  to either file, or a record committed without regenerating them, fails CI.

### The values

`ld_registry.rows.ld_values` gives each record's values in the columns below,
typed (whole numbers, numbers, text), with `None` for a value the record does
not hold. The TSV and STORES.md render them; the Analysis Catalog's table
(#537) reads them as they are, so a missing value stays `NULL` there.

### `ld-resources.tsv`

One row per record and one per LD panel (below), in id order, under this header:

```tsv
ld_id	label	kind	provenance	status	used_for	ancestry	source_panel	n	k	reference_assembly	format_version	representation	n_variants	n_blocks	store_bytes	genotype_bytes	r_scale	near_bp	far_bp	t_far	t_partner	created_at	build_wall_s	built_with	source	licence	location	record	issue	notes	default	access_posture
```

**A value the record does not hold is an empty cell, never `0` and never `-`.**
Each column is the record field of the same name, except:

| column | value |
|---|---|
| `provenance` | `provenance.source_kind` |
| `ancestry`, `source_panel`, `n`, `k`, `reference_assembly`, `format_version`, `n_variants`, `r_scale`, `near_bp`, `far_bp`, `t_far`, `t_partner`, `created_at` | `provenance.<column>` |
| `representation` | by `kind` first. For an `ld_store`, `pairwise r (Near Band, Far Pairs)`, with `, Partner Rows` when the record has `provenance.t_partner`. For a `genotype_store`, `pgen + sidecar, r computed per query` |
| `n_blocks` | empty for a record: an LD panel's (below) |
| `store_bytes` | `measured.store_bytes` |
| `genotype_bytes` | `measured.genotype_bytes`; empty for an LD Store |
| `build_wall_s` | `provenance.wall_seconds`, rounded to a whole second |
| `built_with` | `ogld <provenance.software.ogld> (<rebuild.script>)` |
| `source` | `provenance.source_description`. For `source_kind` `ld_matrix`, rendered from its fields, never as JSON: `<url> (<transformation>), lifted over by <file name of liftover_chain>; <qc>` |
| `record` | `stores/ld/<ld_id>/record.yaml` |
| `default` | `1` for a record that declares `default: true`, empty otherwise. The first column after the draft's 31 (#537) |
| `access_posture` | `access_posture`: `public`, `controlled` or `embargoed`, the Store Releases' vocabulary (`release.yaml`). Required: a record or listed panel without one is refused, never read as `public` (#552) |

A number is written as Python writes it: `t_far` keeps every digit the Store
recorded.

### LD panels

An LD panel (a `kind: ld_panel` Reference Resource, ADR 0011) is listed beside
the records but is not one: no Store holds its provenance, and its row is read
from `resources/reference-resources/<resource_id>/resource.yaml` by
`ld_registry.panels.panel_rows(resources_root)`, which calls
`ogstores.resources.load_resource_declaration`. The declaration is the
panel's one writer, so its row cannot drift from it. `ld_registry.rows.ld_values`
is not involved.

One declaration gives one row **per ancestry** in its `ancestry`, with:

| declaration field | column |
|---|---|
| `ld_ids.<ancestry>` | `ld_id`. Required for every declared ancestry, and for no other: a missing entry is refused, naming the file and the ancestry. An id is assigned once, so a repeated one is refused too |
| `ancestry`, `resource_id`, `used_for`, `licence` | required: a declaration without one is refused, naming the file and the field. `ancestry` has at least one entry |
| `access_posture` | `access_posture`, required, one of a record's values |
| `resource_id`, with ` (<ancestry>)` when the declaration has several | `label` |
| `kind` | `ld_panel`; `provenance` is `genotypes` |
| `status` | `status`, as declared. A panel's role is not its status: the calibration control is `available`, and its `used_for` says it is not used for completion |
| `used_for`, `licence`, `index_notes` | `used_for`, `licence`, `notes` |
| `ancestry` | `ancestry` |
| `source.cohort` | `source_panel` and `source` |
| `source.n_individuals` | `n` (one value, or one per ancestry) |
| `genome_build` | `reference_assembly` |
| `ld.representation`, `ld.components_cumvar_target` | `representation`: `per-block eigendecomposition (.ldeig.npz)`, then `, <target> cumulative variance` when the declaration holds a target |
| `ld.n_variants`, `ld.n_blocks`, `ld.bytes` | `n_variants`, `n_blocks`, `store_bytes`. Per ancestry for a multi-ancestry panel (a scalar there is refused); a single-ancestry panel may declare a scalar. An absent count is an empty cell; a per-ancestry map (and `source.n_individuals`) that lacks a declared ancestry, or names another, is refused, naming the file, the field and the ancestry. A value kept as declared stays as declared |
| `location`, `ancestry_dir`, `physical_directory` | `location`: `<location>/<ancestry>` for a multi-ancestry panel; `<location>/<ancestry_dir> (-> <physical_directory>)` for an alias; else `location` |
| the file's path | `record` |

**A panel the registry no longer lists** keeps its declaration, because Build Recipes
name it, but replaces `ld_ids` with `unlisted`: one sentence saying why. It gives no
row. A declaration with both is refused, and so is one with neither, through the
`ld_ids` check above, so a forgotten id is never a missing row. The sorted-form
(ALID-keyed) completion panels left this way on 8 December 2026 (#576):
`ukb-hg38-eur-ld`, `hgdp1kgp-hg38-ld` and `hgdp1kgp-hg38-amr-ld`, which held
OGL-00013 to OGL-00017.

Every other column is empty. **A count the declaration does not hold is `None`,
an empty cell, never `0`:** the UKB EUR panel's variants and bytes stay empty,
because no session reads its directory.

The counts are measured on the host from each panel directory, by
`tools/ld-panel/measure_panel.py`: `n_blocks` is the `.ldeig.npz` files,
`n_variants` the rows of every block's `.tsv`, `bytes` the size of every file
under the directory (`ogstores.store_size.store_size_on_disk`, a stat of each, so no directory entries).

**A CPRA-native panel** (`opengwasdb ld panel`, format `cpra_native`;
opengwasdb#428, #539) declares one ancestry and a `cpra_panel` mapping (#576):

| field | value |
|---|---|
| `digest` | the panel's identity: `opengwasdb ld-panel-digest <location> --ancestry <ancestry> --byte-genome <genome>`, a sha256 in lower-case hex. It hashes each file's path under the ancestry's directory, its size and its sha256, so a move does not change it |
| `sequence_digest` | its Byte Genome's digest, the one its manifest records |
| `sources` | its source Stores, in the manifest's order, each with exactly `ld_id` (its record), `kind`, `id` (the Store's panel id) and `digest`, the Store's `engine_provenance_sha256`, which is the digest the manifest names it by. A source that is a published LD release, which the engine read directly (`panukb_matrix`, opengwasdb ADR 0121), has no record: its entry holds exactly `kind`, `id`, `digest` (the manifest's) and its https `url`, and its `id` must be the panel's own ancestry's release, `UKBB.<ancestry>.ldadj`; SAS's is `UKBB.CSA.ldadj`, Pan-UKB's name for the group (opengwasdb ADR 0121) |

The index refuses, naming the file and the source, a declaration whose source
is no valid record, or a record of another kind, panel id, ancestry or engine
digest, or of a Byte Genome other than the panel's `sequence_digest`
(`ld_registry.panels.lineage_errors`). A source named by the registry's
`provenance_sha256` is therefore refused wherever the two digests differ. The
manifest (`cpra_panel.json`) names its sources' and regions files' locations as
they were when it was generated; it is inside the digest and is never edited,
so the declaration's `cpra_panel.sources` and `ld.block_files` (each regions
file's repository path and sha256) are what name them now.

A panel registered since 25 December 2026 is kept in a directory named by its id,
`/data/opengwasdb/reference/<ld_id>/panel`, and its `resource_id` is a bare name with
no format or digest in it. The earlier ones (OGL-00007 to OGL-00012) keep theirs.

**An LD panel's id must not be a record's.** The index refuses a collision,
naming the id and the panel, before it writes anything
(`ld_registry.index.IdCollision`).

### STORES.md

An `## LD resources` section after the Store Releases, with a subset of the
columns: id, label, kind, status, ancestry, n, k, format, variants, bytes and
licence. An empty cell is `-` there, as in the rest of STORES.md.
