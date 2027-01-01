# OpenGWASDB Store Operations

This context describes the planning and operational language for expected and produced OpenGWASDB store assets.

## Language

**Store Registry**:
The authoritative record of intended and produced Store Releases, including their identity, source inputs, build recipes, release lineage, and operational priority.
OpenGWASDB's former Analysis Catalogue model is superseded by this registry boundary and by OpenGWASDB-owned store metadata carried with each built Store Release. The Analysis Catalog, generated from these Release Bundles, separately lists the Analyses of served Store Releases.
_Avoid_: catalogue, service catalogue (for this registry: it records releases, it does not list Analyses)

**Analysis Catalog**:
The cross-Store listing of every Analysis of every served Store Release, naming each one `<store_id>:<analysis_id>` so that an identifier always resolves in exactly one Store. It is generated from Release Bundles and the small per-Analysis `analyses.tsv` of each built Store Release, never from a Store's association payload, and it holds the serving decisions the registry does not make: which Store Releases are listed, kept as placeholder rows, excluded or refused, and why, with each Store's Store Layout, Association Coverage, completion state and Access Posture. How it is stored, versioned and published is recorded in ADR 0039. Its ancestry breakdown is Assigned Ancestry, with `META` for an unassigned Analysis whose Source Ancestry Label is exactly `META`.
_Avoid_: store registry, service catalogue, Analysis Catalogue (OpenGWASDB's former model)

**Analysis Type**:
The classification of an Analysis by outcome type (binary or continuous) and trait class (phenotype or molecular). The Analysis Catalog derives both once, at build time, from the Analysis's own Release Manifest fields: binary when its sample size kind is case-control or its stored effect scale is log odds ratio, continuous for an SD effect with any other sample size kind (`total`, `effective` or `variant_level`), and no outcome type otherwise; molecular when it has a context, tissue or trait chromosome, phenotype otherwise. They are catalog-derived labels for counting and filtering, not registry facts, and no Release Manifest column holds them.
_Avoid_: trait type, study type

**Access Posture**:
The declared availability category for a Source Collection or Store Release, such as public, controlled, or embargoed.
_Avoid_: access control, authorisation

**Build Priority**:
The ordering of what should be produced next, based on value, readiness, cost, risk, and strategic fit. No longer registry metadata: it is decided in the issue tracker (ADR 0028).
_Avoid_: scheduler state, job priority

**Source Collection**:
A homogeneous upstream set of summary-statistics inputs with one Source Format and one Source Reader Capability, recorded with its Source Provider, provenance, location, access constraints, redistribution terms (permitted, refused or unknown, with their URL and the date they were read; only permitted enters a public Store, ADR 0046 §6), and validation state. Several Store Releases can come from one Source Collection, each through its own Selection.
_Avoid_: input folder, data dump

**Source Provider**:
The organisation or repository Source Collections come from, such as the GWAS Catalog, FinnGen, OpenGWAS or dbGaP. Acquisition and the metadata adapter are written once per Source Provider where it delivers consistently -- every GWAS Catalog collection shares them -- and once per Source Collection where it does not: dbGaP is a host whose datasets each look different, so each is its own Source Collection (MVP `phs002453` is one) with its own adapter, sharing only common dbGaP plumbing. A Column Map is always per Source Collection.
_Avoid_: host, repository (as a separate concept), source

**Source Inventory**:
The frozen reconciliation, for one Selection, of the Analyses a Source Collection intends (its Source Metadata Table) against the files acquisition produced (its Acquisition Manifest): each selected Analysis with its source IDs, location, checksum, size and readiness. Freezing fails loudly on a selected Analysis with no file, a file no Analysis claims, or a duplicate; a directory listing is never the intent. A selected Analysis whose Acquisition Manifest row records why no file could be acquired is an explained absence, not a missing file: it stays in the Source Inventory as a non-ready row and never becomes a release member. The selected rows of both connector files are frozen beside the inventory.
_Avoid_: release manifest, store manifest, discovered file list

**Acquisition Manifest**:
What acquisition produced for a Source Collection: each file fetched, extracted or converted, with its location, size and checksum. It records what is available, never what is intended. A row may instead record why a file could not be acquired, with a non-ready readiness status and the error, so freeze can tell an explained absence from a silent one. A file acquisition changed also records the original it came from, with that original's location and checksum and the tool that changed it, so a Release Bundle traces back to what the provider published. Acquisition changes a file only for a structural change a Column Map cannot express, such as splitting one file into one per Analysis, or to filter it to its release's region policy, for scale: then the lineage also records the policy's parameters, the QC-panel positions are always kept so Analysis Resolution can still measure ancestry and phenotype SD, and the original is deleted once the filtered file's checksum is recorded. A reviewed effect-scale repair also records the fault and repair, and keeps its original (ADR 0046 §9). A GRCh37 source a Shared Hybrid takes is lifted to a GRCh38 GWAS-SSF file: its lineage also records the chain file, both reference sequences, the converter's version and the rows lost by reason, and the original is kept (ADR 0046 §3). One exception is historical: a file whose original was deleted before acquisition recorded lineage -- Chen 2023's, filtered by the retired R generator -- records the original's size instead of its checksum, with the evidence committed at the time. No checksum is ever invented, and every new acquisition records one.
_Avoid_: download log, source inventory

**Selection**:
The subset of a Source Collection's intended Analyses that one release takes, declared in its release config by rule or by list -- all of them, a Trial Store Release's handful, or one ancestry group. Freezing requires only the selected Analyses, and the Source Inventory records the Selection it was frozen for, so a subset is visible in the bundle rather than implied by which metadata was used. One Selection gives one candidate Release Bundle: a Source Collection split into several Store Releases is several Selections, which share Resolution Records but never route an Analysis from one Store Release to another.
_Avoid_: sample, pilot set, partial acquisition, routing

**Source Metadata Table**:
The per-Analysis source metadata a Manifest Generator reads, in one canonical set of columns whatever the Source Collection: Source Analysis ID, Source Trait Label, source ancestry, sample size, trait type and declared effect scale, genome build, publication and licence. A source-specific adapter writes it from the provider's own metadata -- an API, a manifest, a study table -- and it is frozen with the Source Inventory, so generation reads no live source and a metadata change is a reviewed re-freeze rather than a silent difference between runs.
_Avoid_: candidate table, candidates table, metadata resolver output

**Source Bundle**:
A named group of source files shared by one or more Analyses when a single `source_file` column is insufficient.
_Avoid_: store release, source collection

**Source Format**:
The structural format of upstream summary-statistics inputs, such as GWAS-VCF, GWAS-SSF, BESD, or custom tabular.
_Avoid_: source collection, store layout

**Source Reader Capability**:
The OpenGWASDB capability assigned to a Source Collection for reading and normalising all analyses in that collection. For tabular sources it is OpenGWASDB's generic tabular reader together with the collection's Column Map; a dedicated reader remains only for a Source Format a Column Map cannot describe, such as GWAS-VCF or BESD.
_Avoid_: source format, build recipe

**Column Map**:
The declaration, one per Source Collection, of how OpenGWASDB's generic tabular reader reads that collection's files: which provider column supplies each required and optional field, and the collection's conventions -- missing-value tokens, effect type, p-value form, which allele the effect and frequency refer to, chromosome spelling and genome build. An undeclared required field or an unknown key is a refusal, never a guess. It travels in the Release Bundle, checksummed, so Analysis Resolution and Store Release Build read every file the same way. Files that need different Column Maps belong to different Source Collections.
_Avoid_: header mapping, schema, reader config

**Manifest Generation**:
The workflow that turns a frozen Source Inventory into a candidate Release Bundle. A Manifest Generator selects and resolves the Analyses, applies the release policy, and emits the bundle into the Store Registry with Release Status `candidate`. It never builds, validates or publishes a Store, and it meets Store Release Build only at the Release Bundle (ADR 0035).
_Avoid_: Phase B, candidate generation, build phase

**Manifest Generator**:
An orchestration program that discovers or selects upstream inputs from a Source Collection and emits a candidate Release Bundle.
_Avoid_: selector, manifest script

**Analysis Resolution**:
OpenGWASDB's pass over one Analysis's source file that measures what release decisions need -- ancestry fit, allele alignment against a reference, phenotype SD, allele-frequency and imputation-quality state -- and records the measurements in a Resolution Record. Every Analysis Manifest Generation admits is resolved, without exception: a Source Format OpenGWASDB cannot yet resolve is a gap in OpenGWASDB, and its Source Collections wait for it rather than entering a Release Bundle on declared values. Manifest Generation decides from the record and never computes these statistics itself (ADRs 0012, 0017).
_Avoid_: metadata resolution (fetching source metadata is not resolution)

**Resolution Record**:
What Analysis Resolution measured for one Analysis's source file under one set of references and settings. It belongs to the Analysis, kept once per Source Collection, not to a Store Release: every Selection that takes the Analysis reuses a matching record, and a changed file, reference or setting makes a new one. Each candidate Release Bundle names the records its decisions came from.
_Avoid_: resolver output, QC report

**Resolution Area**:
Where a Source Collection's Resolution Records are kept, `<resolution-root>/<source_collection_id>/`: shared by every Selection of the collection, resolved into by one run at a time, and never read by Store Release Build. Its kept records are write-once; a candidate's resolution receipt names the ones it used. The resolution root is deployment configuration, like the Artifact Root, never a release config value.
_Avoid_: shared records dir, resolver cache

**Quality Check**:
A named release-policy test of one measurement of an Analysis, from its Resolution Record except where OpenGWASDB does not measure it yet (then a reviewed listing), against a threshold or, for a status, the values it accepts, with its consequence fixed when the check is defined: an exclusion (the Analysis stays in the Release Manifest as an `exclude_from_build` audit row with the check's reason) or a warning (the Analysis stays in and the finding is recorded). OpenGWASDB measures; Manifest Generation holds the threshold, a shared default a release may override and records, and records every Analysis's measurement whether it passes or not. An exclusion decides membership, so Quality Checks run before the Release Bundle exists; checks on a built Store are Store Release Build's validation and cannot change membership. Release policy that tests no measurement, such as a missing Resolution Record, is not a Quality Check.
_Avoid_: QC panel (a variant extraction panel, not a check), validation (of a built Store)

**Store Release Build**:
The workflow that turns an accepted Release Bundle into a built, validated and published Store Release, run through `pixi run release`. It builds only a bundle whose Release Status allows a build (`accepted`, `built` or `validated`), and it never regenerates a bundle (ADR 0035).
_Avoid_: Phase A, release pipeline, build phase

**Release Bundle**:
The Store Registry directory `stores/<store-id>/` that Manifest Generation and Store Release Build meet at, and the only thing they share: `release.yaml` (identity, lineage, Release Status and provenance), `build.yaml` (the Build Recipe), `analyses.tsv` (the Release Manifest), `validation.yaml` (the Validation Record), sidecars, and, for a Source Collection read through a Column Map, that map (in `column_maps/`, checksummed by the Build Recipe). Manifest Generation emits it as a candidate, a human accepts it, and Store Release Build consumes it. A candidate and an accepted Release Bundle are the same thing at different Release Statuses. An accepted Release Bundle is immutable, except in exactly four ways. Only the fourth changes its membership. None changes an existing Store-writing step or its inputs; the fourth adds new steps for the Analyses it adds: an Observed-Only bundle may gain a completion block to declare reference completion (ADR 0037); its Build Recipe's `post` block may gain re-runnable in-place additions (a Rho Matrix, Clumps with their LD Store mapping, a standalone Top-Hit Index, an overview), which are added to the published Store in place (ADR 0044); observations about its built Store may be recorded into its Validation Record's `observed` block (#502); and a published Increment Bundle folds in: its rows are appended to the Release Manifest and its per-Analysis sidecars, and the rows it drops become `exclude_from_build` audit rows (ADR 0045).
_Avoid_: Release Manifest Candidate, candidate bundle (as a separate kind), release directory

**Increment Bundle**:
A declared change to the membership of a published Reference-Completed Hybrid or Dense Store, held in its Release Bundle at `increments/<nnnn>/`. Its `increment.yaml` holds the change's own status (candidate, accepted, published or withdrawn), reason, drops, the owner's acceptance bound to the reviewed ids and the files' digest, and, for a defect removal, a Release Erratum. Its `analyses.tsv` and sidecars hold the rows it adds. An Increment Bundle of a Shared Hybrid may take rows from several Source Collections: `source_snapshot.sources` lists each with its frozen inventory, resolution receipt, digests and redistribution terms, and `sidecars/source_collections.tsv` names each row's (ADR 0046 §2). OGS-00009's does the same, by the owner's exception, from the UK Biobank data sets named there. Any other takes them from its bundle's own. Its `source-record.json` holds the owner-attested facts the published Store Release did not record. Beside adds and drops it may declare replacements, published Analyses rebuilt from a repaired source under their own ids (each with its fault and issue, and listed in the Release Erratum), and re-admissions, excluded audit rows never admitted, each saying what changed and where its new evidence is (ADR 0046 §8, §11). A replacement or re-admission is not a drop: the new row takes the old one's place, the bundle keeps one row per id, and the old rows stay in the increment's `superseded/`. It touches no other bundle file until the increment route publishes it, by a Splice, as a new Store Release under the same Store id, and folds it into the Release Bundle (ADR 0045).
_Avoid_: delta, patch, partial re-emit, Increment (for the bundle; the Increment is the engine's built Store)

**Splice**:
The engine operation, `opengwasdb splice-release` (opengwasdb ADR 0112, ADR 0125), that writes a new Store Release from a published Reference-Completed Hybrid or Dense one by dropping Analyses, adding those of an Increment, or both. An Increment is the small, never-published release of the same layout that opengwasdb builds and completes from the Analyses to add. A Dense Store's Variant Axis never changes: an added Analysis's variant with no row there is dropped, and the release says how many each lost. A drop-only Splice has none. The registry publishes a Splice only through an accepted Increment Bundle (ADR 0045).
_Avoid_: merge, append, patch (a Store)

**Release Manifest**:
The membership table of a Release Bundle, its `analyses.tsv`: the concrete Analyses and Traits that the Store id's current published Store Release holds, from one Source Collection or, for a Shared Hybrid, from the set its bundle and its published Increment Bundles name (once an Increment Bundle is published, the rows it adds are appended and those it drops become audit rows), with their source files, checksums, metadata and per-Analysis build inputs, including the `exclude_from_build` audit rows.
_Avoid_: study list, input list, release bundle (for the whole directory)

**Analysis**:
One statistical analysis of one Trait, producing associations between that Trait and variants. Every Analysis in a Release Manifest has a stable registry analysis ID and source or ontology metadata describing the analysed Trait where available.
_Avoid_: dataset, trait, phenotype

**Source Analysis ID**:
The analysis identifier supplied by the upstream Source Collection and preserved in the Release Manifest as provenance.
_Avoid_: analysis ID, trait ID

**Trait**:
A measured or derived biological outcome analysed against genetic variants. Every Trait in a Release Manifest has a trait ID, assigned by the registry when a stable upstream ID is unavailable.
_Avoid_: phenotype, analysis

**Source Trait ID**:
The trait identifier supplied by the upstream Source Collection and preserved in the Release Manifest as provenance.
_Avoid_: trait ID, analysis ID

**Build Recipe**:
A declarative description of the release shape to produce from an accepted Release Bundle, including layout, completion mode, indexing, validation, and execution parameters.
_Avoid_: pipeline, script, release manifest

**LD Store Registry**:
The registry of LD Stores, the LD Store records under `stores/ld/`, and the `ld-resources.tsv` index generated from the records and from the `ld_panel` Reference Resource declarations, which list the LD panels beside them (ADR 0042). An LD Store is not a Store Release: it has an `OGL-` id, not an `OGS-` one, and no Release Bundle.
_Avoid_: LD catalogue, ld-stores list

**LD Store record**:
One LD Store's `stores/ld/<ld_id>/record.yaml`: what a person writes (label, status, licence, use), how to rebuild it (written by the build that made it, or by a person for a Store built before the registry), and what the record writer reads from the Store's own provenance through `opengwasdb ld info`, with that provenance's digest. Its rebuild section is not a Build Recipe.
_Avoid_: LD manifest, LD Release Bundle

**Reference Resource**:
An auxiliary build-time resource such as an LD reference panel or genome reference used by a Build Recipe without becoming the Source Collection for a Store Release.
_Avoid_: source collection

**Indexed Variant Subset**:
A named, optional, rebuildable Dense-store query index over a caller-supplied set of canonical ALIDs, built from a maintained variant-list Reference Resource as a derived artifact after the Store exists and before overview and validation (opengwas/opengwasdb ADR 0061; stores epic #214). It is not part of Store validity: deleting it leaves a valid release and no query answer changes.
_Avoid_: projection, membership index, HM3 store

**Store Audit**:
A read-only reconciliation of a built Store Release against what the Store itself records, run as `python3 -m ogstores.audit reconcile <store> --output <evidence.json>` (stores #372, epic #371). It reads the Store's own artifact and its own record -- `manifest.json`, its variant table, its variant-major CSR index and `records/build.json` -- and never a Build Recipe, which is why it can disagree with a Store nobody can rebuild. Its words for the axis: a **Dense-axis entry** is a shared-axis variant the Dense Component holds; an **off-panel axis entry** is one it does not; and an entry's **observed occupancy** is whether the Ragged Overflow holds at least one surviving observed association for it. An audit neither admits, filters, repairs nor publishes: a disagreement is evidence for the operator's release decision, not a change to the release.
_Avoid_: validation (a Store Audit reads a built Store; validation is Store Release Build's), release gate, repair

**Store Layout**:
The storage organisation used for a Store Release, such as dense observed-only, dense reference-completed, ragged observed-only, ragged reference-completed, or hybrid.
_Avoid_: source format

**Shared Hybrid**:
A Hybrid Store Release of unrelated studies in one ancestry, defined by its ancestry, reference inputs, resolver settings and admission policy rather than by where its files came from (ADR 0046 §1). Its release config declares `shared_hybrid: true`, its bundle's `release.yaml` records `shared_hybrid: {ancestry: <superpopulation>, policy_digest: <sha256>}` (one ancestry, never multi-ancestry, and the digest of the shared policy every row must meet), and its Increment Bundles may take Analyses from several Source Collections, each read through its own release config. Every Source Collection shares the bundle's policy, setting by setting, the Column Map included until the builder can read one per source; its reviewed per-Analysis tables and metadata defaults are its own and are recorded; its Resolution Records stay in its own Resolution Area. The same file under two ids is not two Analyses: it goes to alias review. Every other Store keeps the one-source rule: a large set from one study or biobank stays its own Store. The owner has made two exceptions: several UK Biobank data sets in OGS-00009, and Biobank Japan in OGS-00032 (ADR 0046, 29 December 2026).
_Avoid_: multi-source Store, merged Store, legacy Hybrid

**Yardstick**:
The fixed query workload, run against one representative Store of each GWAS Store Layout and each kind of LD Store, once at the finish of every epic that changes the engine, to show how query time, peak memory and size change as the engine changes. Not a gate: it records.
_Avoid_: benchmark (the opengwasdb `benchmarks/` harnesses are one-off), performance test, gate

**Store Composition Rule**:
A release-level admission rule deciding which Analyses may share one Store's variant axis, applied after every other membership decision. A shared Store admits only Analyses whose rows were MAF-filtered (ADR 0033); an otherwise admissible Analysis it refuses is excluded as `not_maf_filtered` and belongs in a separate Store Release.
_Avoid_: routing rule, panel policy

**Store Release**:
A versioned, validated OpenGWASDB analytical asset that Store Release Build produces from an accepted Release Bundle and material Build Recipe choices. Each published Store is immutable. A Store id names a sequence of Store Releases, each identified by its `release_id`: an accepted Increment Bundle is published as a new Store Release under the same id, the previous one archived under `replaced/<UTC>/` (ADR 0045, amending ADR 0004). A reference-completed Store Release is published twice under one id: its completed Store replaces its Observed-Only Store (ADR 0037). Re-runnable in-place additions declared after publication (a Rho Matrix, Clumps, a Top-Hit Index where a standalone step builds it; a Dense build and every completion build it inline) are added to a reflink copy of the published Store, which replaces it through the same publication transaction, the previous one archived (ADR 0044). Before the project's first release, issue #326 authorises one re-encode, in place, of a published format-0.2.0 Dense Store's `se` and `se_exception_index` Blosc codecs: a physical-representation-only change (the `typesize` moves to the stored dtype's item size) that is proven decoded-equal across the full array and recorded in a checked `records/se-reencode.json`. It sets no precedent after release. Issue #409 authorises a second, different one-off before that release: `eaf_reference`, its HM3 copy and the `eaf` of imputed top hits of one completed Dense Store are rewritten in place as `1 - x`, because the completion panel's frequency was the other allele's. That change alters decoded values, so it is not a representation exception but a corrected value set, proven by an orientation guard (r against observed EAF before and after), recorded in `records/eaf-reference-flip.json` and published as a Release Erratum.
_Avoid_: database, live store

**Trial Store Release**:
A deliberately small Store Release used to exercise a distinct Source Collection, Source Format, or Store Layout while developing and testing the generic release pipeline; it is not a phase of a production Store Release.
_Avoid_: pilot store, pilot release

**Rehearsal Run**:
A representative subset run within Store Release Build for a Store Release, producing stage reports for one explicit human review gate before the full build proceeds. Not a Preflight.
_Avoid_: preflight run, pilot run, pilot phase, trial run

**Preflight**:
The checks that refuse a run before it reads or writes anything costly, with one meaning in each workflow. In Manifest Generation, `pixi run preflight` is the inventory-readiness gate: it proves a frozen Source Inventory and the release config before candidate selection, and reads no association rows. In Store Release Build, it is the release entry point's pre-write checks: its dry run and its refusals (Release Status, published releases, leftover snapshots, runtime and resources), before any snapshot or build work. A Preflight never builds anything.
_Avoid_: preflight run (see Rehearsal Run)

**Emit**:
Manifest Generation's act of writing a candidate Release Bundle into the Store Registry: staged, checked against the Release Bundle contract and Manifest Generation's own rules, then moved into `stores/<store-id>/` atomically. Only Manifest Generation emits, and it never emits over an accepted bundle.
_Avoid_: publish (a candidate), finalise (a candidate), register (a candidate)

**Release Artifact**:
A large material file or directory produced or consumed while building a Store Release, such as filtered source files, transient work files, build logs, or the built OpenGWASDB store. Release Artifacts live outside the Store Registry repository under the Artifact Root, one directory per Store Release, so a release's artifact path is the identifier-derived `<artifact-root>/<store-id>/` (ADRs 0022 and 0030).
_Avoid_: release bundle, manifest

**Publish**:
Store Release Build's act of moving a validated Store from its staged `.partial` path to its final path under the Artifact Root, as one recoverable transaction recorded in `publication.json`. To finalize is only to complete that transaction. Only Store Release Build publishes.
_Avoid_: emit (a Store), publish (a candidate)

**Artifact Root**:
The deployment-configured directory under which every Store Release's Release Artifacts live, one directory per Store Release id (`<artifact-root>/<store-id>/`). It is not a Release Bundle field: a bundle is immutable once accepted, so the root resolves from deployment configuration -- a workflow config override, the `OPENGWASDB_ARTIFACT_ROOT` environment variable, the repository `ogstores.yaml`, then the built-in default -- so one bundle can be built on CI, a laptop, or the production host.
_Avoid_: output directory, data root

**Artifact Root check**:
The read-only comparison of the Store Registry with the Artifact Root on one host, run as `pixi run check-artifact-root` (stores #510). It reports a built or validated bundle with no Store at its path, a release directory with no bundle, a Store whose bundle says it is not built or is retired, a broken `by-label` link, and a pending publication or staged Store. It never changes the registry or the disk, and its dated report is committed; the readiness view reads only committed records, so this is the one check that looks at the disk.
_Avoid_: reconcile (the Store Audit's), audit

**Work Root**:
Where Manifest Generation keeps its working files for one Store Release, `<output.work_root>/<store-id>/`: its freeze and preflight reports, resolver manifest, log, the run's resolver index and resolution receipt, and the rendered bundle before it is emitted. Resolution Records are not kept here but in the Resolution Area. Store Release Build never reads a Work Root.
_Avoid_: release directory, family bundle directory

**Release Lineage**:
The `derived_from` relationship between Store Releases, such as corrected releases and other derived releases. Within one Store id, each published Increment Bundle adds a link from the previous `release_id` to the new one. The link is recorded in the Validation Record's `increments` list and in the Store manifest's `provenance.lineage` (ADR 0045). Reference completion is no longer a lineage edge: it replaces a Store under its own id (ADR 0037). Two-id pairs from before that decision keep their `derived_from` edge.
_Avoid_: source lineage

**Observed-View Check**:
The check that a completed Store reproduces every observed association of the Observed-Only Store it is about to replace. It gates that replacement (ADR 0037).
_Avoid_: equivalence check, parity check

**Release Status**:
The registry lifecycle state for a Release Bundle: candidate, accepted, built, validated, superseded, or withdrawn.
_Avoid_: job state, scheduler state

**Association Coverage**:
What associations a Store Release is expected to hold, declared in its Release
Bundle and passed to the builder (ADR 0040). One of four values:

- `gwas`: every association the source reports, genome-wide.
- `cis`: a cis window around each Analysis's target, and nothing else.
- `cis_and_signals`: a cis window plus significant signals elsewhere.
- `signals_only`: significant signals and their flanks, with no cis window.

A region-filtered release declares `cis_and_signals` or `signals_only` as its
region policy. The vocabulary is OpenGWASDB's too (opengwas/opengwasdb#298),
which renamed its `full` to `gwas`; the registry's retired `full_gwas` and
`cis_plus_signals` read as `gwas` and `cis_and_signals`.
_Avoid_: per-analysis coverage, coverage type, full GWAS, full, cis-plus-signals

**Validation Record**:
A release-level summary of validation status, checks, tool versions, timestamps, and pointers to detailed logs or benchmark reports.
_Avoid_: validation log, build report

**Trait Annotation**:
Descriptive metadata about traits in a Store Release that may be curated after release without changing the analytical asset itself.
_Avoid_: trait release, study manifest

**Source Trait Label**:
The trait label supplied by the upstream Source Collection and preserved in the Release Manifest as provenance.
_Avoid_: curated trait label, analysis label

**Analytical Metadata**:
Metadata that affects the interpretation of association statistics in a Store Release, such as sample size, ancestry, genome build, units, case-control counts, allele conventions, harmonisation assumptions, and Trait Ontology Mapping.
_Avoid_: trait annotation, display metadata

**Trait Ontology Mapping**:
The association between an Analysis's Trait and a controlled-vocabulary identifier appropriate to that Trait — an EFO, MONDO, OBA, or GO term — resolved before build and frozen into the Release Manifest as Analytical Metadata. Source-provided when the Source Collection already supplies one; otherwise resolved against a Canonical Trait Mapping Table, or left unmapped. The paired `trait_ontology_label` is the human-readable name of that ontology term (`carnitine measurement`, `multiple sclerosis`), never the name of the vocabulary or identifier authority that issued the identifier. Where no acceptable term exists it is left empty rather than backfilled with an identifier of another kind: a gene's Ensembl ID is Target annotation, not a Trait identity, and belongs in the target sidecar and the cis coordinates. A wrong mapping is corrected the same way any other Analytical Metadata error is: via a Release Erratum, not a silent edit.
_Avoid_: trait annotation, ontology term

**Analysis Label**:
The human-interpretable display name for an Analysis's subject, drawn from whichever identity concept is native to the Store Release — a trait name for phenotype-centric Analyses, a gene symbol for single-target gene-centric Analyses, and the assay identifier (a SomaScan SeqId) for an aggregate assay that measures several targets at once and therefore has no single honest gene symbol.
_Avoid_: trait label, display name

**Trait Ontology Mapping Method**:
The controlled value describing how a Trait Ontology Mapping was produced, such as source-provided, canonical-table lookup, or unmapped.
_Avoid_: mapping confidence, mapping status

**Canonical Trait Mapping Table**:
A curated, versioned Reference Resource that maps trait labels to ontology terms such as EFO or MONDO, produced by a candidate-generation-and-review process outside any single Manifest Generator, and consulted by generators as a deterministic, offline, build-time lookup rather than a live external call. Beside it, `assessed.tsv` lists the labels that process looked for and did not map; a new Store Release's phenotype labels must each be in at least one of them. It maps Trait labels only; gene, transcript, and UniProt identity is carried as Target annotation and the assay identifier, never as a Trait Ontology Mapping.
_Avoid_: ontology snapshot, mapping service

**Effect Scale**:
The OpenGWASDB controlled vocabulary value describing the scale of stored effects for an Analysis, such as `sd`, `log_or`, or `log_hazard`.
_Avoid_: source effect label

**Source Ancestry Label**:
The ancestry or population label supplied by the upstream Source Collection and preserved as provenance.
_Avoid_: assigned ancestry

**Assigned Ancestry**:
The registry-normalised ancestry label used for store inclusion checks, grouping, and ancestry-specific build choices. It never moves an Analysis into a different Store Release: a Store's Selection decides which Analyses it considers, and a disagreement between Assigned Ancestry and that Selection is a Quality Check. It is one controlled vocabulary on every Analysis — one of the ancestry mixture's super-population codes (AFR, AMR, EAS, EUR, MID, NAF, SAS) or empty when unassigned — so a free-text Source Ancestry Label such as European is never stored here. It is measured from allele frequencies; only when an Analysis's Resolution Record shows its source has none may a release that opts in take the Source Metadata Table's super-population instead, as `source_trusted_no_af` with a warning-level Quality Check result, and a measured ancestry never takes the source's label. A Selection that names no single super-population (`multi-ancestry`) never assigns it at all: the fit is measured and recorded, and Assigned Ancestry stays empty, so nothing is excluded for ancestry. A release that names one may instead opt in to keeping an Analysis the ancestry gates left unassigned, still unassigned, as a recorded warning.
_Avoid_: source ancestry label

**Ancestry Assignment Method**:
The controlled value describing how Assigned Ancestry was produced, such as AF-based assignment, source fallback, source trusted because allele frequencies were unavailable, or unassigned.
_Avoid_: ancestry confidence, ancestry status

**Sample Size Metadata**:
Analysis-level or variant-level metadata describing participant count, case-control counts, effective sample size, or unknown sample-size semantics.
_Avoid_: sample size

**Source License**:
The licence or usage terms attached to an upstream Analysis or source file, inherited from the Source Collection default unless overridden per Analysis. Where a Source Collection keeps a **Licence Table** (`resources/annotations/licences/`, #647), it is the study's own licence, read from the source and recorded with whether it allows commercial use and the sharing of adapted material (`yes`, `no` or `unclear`), and generation writes it from that table.
_Avoid_: access posture, authorisation, redistribution terms (ADR 0046 §6 decides whether a public Store may republish a collection; a Source License says what a user may do with one study)

**Publication Metadata**:
Compact bibliographic provenance for an Analysis or Source Collection, such as DOI, PMID, and consortium.
_Avoid_: trait annotation, analytical metadata

**Release Erratum**:
A recorded correction or warning for a published Store Release, used when an analytical interpretation issue is discovered after publication. Removing a defective Analysis is a Release Erratum too: it is published as a drop-only Increment Bundle, whose accepted `erratum` block the Validation Record's `increments` entry carries (ADR 0045). So is an effect-scale correction: a release `opengwasdb rescale-effects` writes, with each named Analysis's stored SE times one factor and its scale columns corrected, under the same Store and Analysis ids. It is published on its own, never with an Increment, by `publish-correction`, from a reviewed table the Release Bundle keeps, and the Validation Record's `correction` block carries its erratum. Its `effect_scale_corrections` list keeps every such correction for later Increments, and blocks a rebuild that would undo it (ADR 0046 §10).
_Avoid_: metadata update, silent fix
