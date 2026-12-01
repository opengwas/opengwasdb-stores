# Runbook: the X, Y and MT Genotype Stores of the HGDP+1kGP panels (opengwas/opengwasdb#519, build R2)

> **R2 waits for CPRA and LD Store format 0.3.0** (opengwasdb#462). [Owner ruling on opengwas/opengwasdb#526](https://github.com/opengwas/opengwasdb/issues/526#issuecomment-7254288411)
> The checked-in legacy pair is opengwasdb v0.30.0 and ogquery v0.5.0. **The gate covers every step in R2**, including
> sex-file preparation and conversion. Use the coordinated released Stores environment pin with LD Store format 0.3.0,
> Genotype Store format 0.2.0 and their compatible reader. Run the lock check and the separate LD fixture preflight below
> in the resolved Stores task environment before approval. The local preview wheel checks are fixture evidence.

The production commands for build R2 need the owner's approval of the command, host, budget and publication effect
(AGENTS.md, the Store build gates). The released environment preflight uses synthetic fixtures in scratch.
It follows `docs/ld-panel-x-y-mt-runbook.md` (R1), **after R1's step 4** (the conversions and `derived/chrM.hardcalls.vcf.gz` it makes), which makes the reference data, and is built from the recipe in
`docs/spec/ld-store-registry.md` ("The Stores that hold X, Y and MT").

Each of the five panels (AFR, AMR, EAS, EUR, SAS) becomes **three new Genotype Stores**, each with its own record and
a new OGL id, **assigned at approval time** (below), not fixed here: `main` (chromosomes 1 to 22 and X, the unrelated keep), `Y` (Y alone, its effective keep) and `MT`
(MT alone, its effective keep). Nothing published is rebuilt or overwritten; OGL-00007 to OGL-00011 stay as they are.

## What each build needs

Set `BYTE_GENOME` to the approved, absolute GRCh38 Byte Genome data path. Both it and its adjacent `.json` sidecar
must be readable. Use the same reference for main, Y and MT of every panel. The build's record preserves the argument
and the engine's sequence digest.

### Released environment preflight

Use the locked `dev` environment that runs `ld-stores`. Save the package
versions, import paths and CLI help in an existing approval evidence directory
`CHECKS`. `engine-update --check` verifies the lock and the GWAS Store format.
The LD capability evidence comes from the following help checks and fixture runs.

~~~bash
set -euo pipefail
pixi run --locked -e dev engine-update --check | tee "$CHECKS/engine-update.log"
pixi run --locked -e dev python -c \
  'from importlib.metadata import version; import opengwasdb, ogquery; print("opengwasdb", version("opengwasdb"), opengwasdb.__file__); print("ogquery", version("ogquery"), ogquery.__file__)' \
  | tee "$CHECKS/ld-environment.log"
for subcommand in build import; do
  pixi run --locked -e dev opengwasdb ld "$subcommand" --help > "$CHECKS/ld-$subcommand-help.txt"
  rg -- '--byte-genome' "$CHECKS/ld-$subcommand-help.txt"
done
~~~

Run the small CPRA matrix import and Genotype Store build and replay fixtures
from #574 with those same resolved binaries. Use local synthetic data and
scratch paths for their work, outputs and registry. Save the commands and
results with the approval evidence. Set `LD_FIXTURE` and `GENOTYPE_FIXTURE`
to the two scratch Stores that the fixtures built. Capture validation and
check the LD format versions and recorded CPRA sequence digest.

~~~bash
pixi run --locked -e dev opengwasdb ld validate "$LD_FIXTURE" | tee "$CHECKS/ld-fixture-validation.log"
pixi run --locked -e dev opengwasdb ld validate "$GENOTYPE_FIXTURE" | tee "$CHECKS/genotype-fixture-validation.log"
pixi run --locked -e dev opengwasdb ld info "$LD_FIXTURE" > "$CHECKS/ld-fixture.json"
pixi run --locked -e dev opengwasdb ld info "$GENOTYPE_FIXTURE" > "$CHECKS/genotype-fixture.json"
pixi run --locked -e dev python - "$CHECKS" <<'PY'
import json, re, sys
from pathlib import Path

checks = Path(sys.argv[1])
for name, expected in (("ld-fixture", "0.3.0"), ("genotype-fixture", "0.2.0")):
    info = json.loads((checks / f"{name}.json").read_text())
    assert info["format_version"] == expected, info["format_version"]
    sequence = info["cpra_normal_form"]["sequence"]
    assert sequence["assembly"] == "GRCh38" and re.fullmatch("[0-9a-f]{64}", sequence["digest"]), sequence
    print(name, expected, sequence["digest"])
PY
~~~

```
PGEN=/data/opengwasdb/work/ogld/phased_v2_pgen     # $OPENGWASDB_LD_PGEN_V2: <P>/chr{1..22,X,Y,MT}.{pgen,psam,pvar}
KEEP=/data/opengwasdb/work/ogld/keep               # $OPENGWASDB_LD_KEEP:    <P>.keep, sex.tsv
PCS=/data/opengwasdb/work/ogld/pcs                 # $OPENGWASDB_LD_PCS:     <P>.eigenvec
PINS=/data/opengwasdb/ld-stores                    # the published Genotype Stores: <PINS>/hgdp1kgp-v2-<P>/hgdp1kgp-v2-<P>-k10.store
```

- **main**: `chr{1..22}` and `chrX` (X's psam carries `SEX`, 1 or 2, for every sample of `<P>.keep`), `<P>.keep`,
  `<P>.eigenvec`. Its autosome files, keep and PC File are checked against the sha256 of the panel's published
  Genotype Store (OGL-00007 to 00011; `pinning_store` also takes an LD Store, `<PINS>/hgdp1kgp-v2-<P>-k10.store`, where one
  exists). The X files are not in any published Store and are not checked.
- **Y and MT**: `chrY.{pgen,psam,pvar}` (`chrMT` for MT), their effective keep `chr<Y|MT>.keep` and
  `chr<Y|MT>.conversion.json`, written by the engine's conversion beside the fileset, and `<P>.eigenvec`. A Y or MT build
  refuses a keep that is not the one its conversion record names. Each also needs its panel's **main Store built first**, in
  the same `--out`, at `<out>/main/`: it borrows that Store's PC Check (`--pc-check-from`).

The X, Y and MT pgens come from opengwasdb's converter at the pinned release, in an opengwasdb checkout at that tag
(`ENGINE`). Its inputs, and where each comes from:

- **`sex.tsv`**, plink2's `--update-sex` file for every sample, from the engine's `scripts/ld/make_sex_file.py`, which
  reads gnomAD's sample metadata (seconds). Its default output is `$OPENGWASDB_LD_KEEP/sex.tsv`, where the converter looks:
  ```
  cd $ENGINE && pixi run -e dev python scripts/ld/make_sex_file.py \
      --meta /data/opengwasdb/reference/hgdp1kgp-hg38/source/gnomad.genomes.v3.1.2.hgdp_1kg_subset_sample_meta.tsv.bgz \
      --out /data/opengwasdb/work/ogld/keep/sex.tsv
  ```
  It writes a new file beside the keeps and changes none of them. (It is not `members/<A>.sex` of R1: those are per ancestry,
  from the cohort table; this one is for all samples, from the same karyotype, by the same rule.)
- **MT**: R1 step 4's `$OPENGWASDB_LD_REFERENCE/hgdp1kgp-hg38/derived/chrM.hardcalls.vcf.gz` (the converter's `MT_CALLS`),
  so R1 step 4 must have run. **Y**: the unphased chrY VCF under `source/`, which R1 acquired.
- **X**: the phased v2 BCFs under `$OPENGWASDB_LD_PHASED_V2` (default `/data/opengwasdb/work/ogld/phased_v2`): the PAR1,
  non-PAR and PAR2 files `hgdp1kgp_chrX_par1.shapeit5_common.bcf`, `hgdp1kgp_chrX_non_par.full.shapeit5_rare.bcf` and
  `hgdp1kgp_chrX_par2.shapeit5_common.bcf`, which it concatenates into one X fileset. Not R1's plink2 X.

```
cd $ENGINE && pixi run -e dev python scripts/ld/build_hgdp1kgp.py convert --chrom X --chrom Y --chrom MT
# --chrom and --panel are repeatable flags (append), not lists; with no --panel, all five panels. Its default
# --chrom is 1-22, X, Y and MT: name X, Y and MT to leave the autosomes alone. Also --jobs, --threads, --memory.
```

It writes `chr{X,Y,MT}.*` and, for Y and MT, `.keep` and `.conversion.json` under `$PGEN/<P>/`, only new files.
**Time:** the conversions are the engine's, untimed here: R1's measured Y conversion is about 70 s and MT's minutes, and an X conversion from BCFs
about an hour per ancestry (R1's plink2 X, the nearest measured), run `--jobs` at a time, so budget **about 2 hours** and a
few GB (the five panels' X, Y and MT filesets) on `$PGEN`; re-measure on the first panel. Check that each of `chrX.psam`,
`chrY.keep` and `chrMT.keep` exists before building.

## OGL ids: assigned at approval time

The ids are **not fixed in advance**. The Stores need 15 ids, and they are the next free ones at the moment the owner approves the
build: R1 takes none (its panel's identity is opengwasdb#327's digest), but another resource (R3's record, an import) may
claim some first. At 29 Nov 2026 the highest in use was OGL-00018, so the next free were OGL-00019 and up; **run `ls stores/ld`
and `ls resources/reference-resources` at approval time**, give the ids in this order, and write them into the commands
below (`--ld-id`) then:

| panel | main | Y | MT |
|---|---|---|---|
| AFR | `<id 1>` | `<id 2>` | `<id 3>` |
| AMR | `<id 4>` | `<id 5>` | `<id 6>` |
| EAS | `<id 7>` | `<id 8>` | `<id 9>` |
| EUR | `<id 10>` | `<id 11>` | `<id 12>` |
| SAS | `<id 13>` | `<id 14>` | `<id 15>` |

## Before the run

From a clean checkout of this repository at the pinned engine (`opengwasdb.__file__` inside its `.pixi`; no
`PYTHONPATH`), and with plink2 not needed by the builds themselves. Existing Stores must not change; take the listing first:

```
set -euo pipefail
: "${STORES:?set STORES to the absolute path of this checkout}"
cd $STORES
export REF=/data/opengwasdb/ld-stores CHECKS=/data/opengwasdb/work/tmp/ldstores-xymt-check
mkdir -p $CHECKS
export EXCLUDE='' NEW_OK='^hgdp1kgp-v2-(AFR|AMR|EAS|EUR|SAS)-xymt(/|$|[.]main[.]log$)'
source docs/ld-panel-ref-check.sh
ref_snapshot before
trap ref_after_check EXIT          # the after-check runs even when a step fails
```

The check lists every existing entry under `$REF` (`find -printf '%i %s %T@ %m %n %y %P'`) and requires each to keep its
inode, size, mtime, mode, link count and type. New entries may appear only at `hgdp1kgp-v2-<P>-xymt/` and the log files
beside it, `hgdp1kgp-v2-<P>-xymt.main.log` (the check's `NEW_OK`). `$REF` itself, and the directories above a new entry,
may change size, mtime and link count.

**What it hashes.** Every file selected by `find -size -64M` in `$REF`, and 200 of the larger files chosen with a fixed seed. In
`/data/opengwasdb/ld-stores` that is **44,337 files, 1.080 TB of small files** (counted with `find` on 30 Nov 2026), plus 200 of
its 1,033 larger files: not "200 sampled files". R1's check read 0.99 TB in 23.5 min (0.70 GB/s) on the reference tree, so
budget **35 minutes a snapshot**, and about 70 minutes for the pair.

## The commands, per panel

Per panel `P`, one `--out`, in this order (Y and MT need `<out>/main/`). **Commit each record right after its build.** A build
writes `stores/ld/<OGL id>/record.yaml`, and the next build refuses a checkout with an untracked or modified file (main's new
`record.yaml` is what made the Y build refuse). The record is committed as the build wrote it, by explicit path; the
person's fields come in a later commit.

```
P=AFR; OUT=/data/opengwasdb/ld-stores/hgdp1kgp-v2-$P-xymt        # then AMR, EAS, EUR, SAS
ID_MAIN=<id 1>; ID_Y=<id 2>; ID_MT=<id 3>                          # the panel's row of the table above, assigned at approval
cd $STORES
: "${BYTE_GENOME:?set the approved GRCh38 Byte Genome path}"
commit_record() { git add stores/ld/$1/record.yaml \
    && git commit --only -m "LD Store record $1: the $2 Store of $P, as its build wrote it (opengwas/opengwasdb#519)" -- "stores/ld/$1/record.yaml"; }
nohup pixi run ld-stores build --kind genotype_store --store main --panel $P --out $OUT --ld-id $ID_MAIN \
    --byte-genome "$BYTE_GENOME" --pgen-root $PGEN --keep-root $KEEP --pcs-root $PCS --ld-stores-root $PINS > $OUT.main.log 2>&1
commit_record $ID_MAIN main
pixi run ld-stores build --kind genotype_store --store Y  --panel $P --out $OUT --ld-id $ID_Y \
    --byte-genome "$BYTE_GENOME" --pgen-root $PGEN --keep-root $KEEP --pcs-root $PCS
commit_record $ID_Y Y
pixi run ld-stores build --kind genotype_store --store MT --panel $P --out $OUT --ld-id $ID_MT \
    --byte-genome "$BYTE_GENOME" --pgen-root $PGEN --keep-root $KEEP --pcs-root $PCS
commit_record $ID_MT MT
```

(`mkdir -p` of `$OUT` is not needed; the build makes `$OUT/<store>/`. `--ld-stores-root` is for main alone and is refused with
Y and MT.) Each build stages its inputs read-only beside its Store, runs
`opengwasdb ld build --genotypes` then `opengwasdb ld validate` (8 threads), and writes
`stores/ld/<OGL id>/record.yaml` with its `rebuild`; after all fifteen a person writes each record's `label`, `status`,
`licence` and `used_for`, regenerates the index, and commits those. A rebuild of a Y or MT record needs its main Store at its recorded path.

After all fifteen, the trap checks `$REF` (the exit above). Expect `existing entries unchanged (N new entries, all at named paths)`.

## Time and disk

From OGL-00007 to 00011's records (`provenance.build.wall_seconds`, `measured`): **main** 0.15 to 0.3 h each (AMR 0.15,
AFR 0.28), about 5% more for X; Store 1.3 to 2.5 GB plus the staged copies of its inputs, 3.6 to 4.6 GB (AFR the
largest), so 5 to 7 GB a panel. **Y and MT** take seconds each (the real tiny test builds a Y Store in a few seconds) and
under 0.1 GB. The builds are about 1.5 h and about 30 GB for the five panels, on `/data/opengwasdb` (15 TB free).

**Total, once the engine carries format 0.3.0: about 4.7 hours and about 35 GB.** That is: `make_sex_file` seconds; the converter
about 2 hours (estimated, untimed: see above) and a few GB; the two snapshots about 70 minutes (above); the builds about 1.5
hours. The five Store builds could overlap, but the runbook runs them in order: the check, not speed, is the point.


## R3 CPRA preparation v1

This example is for a future CPRA X import after the same coordinated released pin. The earlier Pan-UKB X run produced a
legacy LD Store in format 0.2.0 using FASTA and its own recorded command. Keep that receipt as the evidence of that run.

Set `X_INPUT` to the approved X input directory and `CHAIN` to the approved liftover chain. Set `DONOR` to the approved
CPRA autosomal Pan-UKB Store and `R3_CANDIDATE` to a new absolute output parent. The donor must match the X import's
Byte Genome sequence digest, variant identity and join settings. Use its path read-only. A legacy sorted Store cannot
lend its chromosomes to this CPRA import.

```bash
: "${BYTE_GENOME:?set the approved GRCh38 Byte Genome path}"
: "${X_INPUT:?set the approved X import input directory}"
: "${CHAIN:?set the approved liftover chain path}"
: "${DONOR:?set the approved CPRA autosomal Store path}"
: "${R3_CANDIDATE:?set a new output parent for r3-cpra-v1}"
pixi run --locked -e dev ld-stores import --ancestry EUR \
    --metadata "$X_INPUT/metadata.json" --variants "$X_INPUT/variants-X.tsv.bgz" \
    --chain "$CHAIN" --byte-genome "$BYTE_GENOME" --join-onto "$DONOR" \
    --ledger "$X_INPUT/ledger.json" --parts "$X_INPUT/parts" --threads 16 \
    --work "$R3_CANDIDATE/work" --out "$R3_CANDIDATE/panukb-EUR-X.store" --plan-only
```

Planning writes the plan and lifted tables. Reserve the new work and output paths and obtain approval even for
real-data planning. An approved full import uses the same arguments with its assigned `--ld-id` in place of
`--plan-only` and writes its own record. Its `--work` must be below the output parent for replay.

With that CPRA record present in the registry, re-plan into a different new directory. Set `R3_CPRA_ID` to the
approved record's id and `R3_REPLAN` to the new absolute destination:

```bash
: "${R3_CPRA_ID:?set the approved CPRA record id}"
: "${R3_REPLAN:?set a separate new directory for the replay}"
pixi run --locked -e dev ld-stores rebuild "$R3_CPRA_ID" --out "$R3_REPLAN" --plan-only
pixi run --locked -e dev ld-stores compare-plan "$R3_REPLAN/work/plan.json" "$R3_CANDIDATE/work/plan.json"
```

Replay preserves the reference flag, the part ledger and the donor. It copies a Byte Genome under the original
output parent with its sidecar. An explicitly external Byte Genome and its sidecar are read in place. The original
work directory, output Store and donor are read-only during replay.
