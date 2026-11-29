# Runbook: the X, Y and MT Genotype Stores of the HGDP+1kGP panels (opengwas/opengwasdb#519, build R2)

The exact commands of build R2. This is a document: nothing here has been run, and **no command below runs until
the owner approves its command, host, budget and publication effect** (AGENTS.md, the Store build gates).
It follows `docs/ld-panel-x-y-mt-runbook.md`, which makes the reference data, and is built from the recipe in
`docs/spec/ld-store-registry.md` ("The Stores that hold X, Y and MT").

Each of the five panels (AFR, AMR, EAS, EUR, SAS) becomes **three new Genotype Stores**, each with its own record and
a new OGL id: `main` (chromosomes 1 to 22 and X, the unrelated keep), `Y` (Y alone, its effective keep) and `MT`
(MT alone, its effective keep). Nothing published is rebuilt or overwritten; OGL-00007 to OGL-00011 stay as they are.

## What each build needs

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

The X, Y and MT pgens come from opengwasdb's converter at the pinned release (v0.30.0), in an opengwasdb checkout at
that tag (`ENGINE`), after the reference data of the ld-panel runbook exist (the gnomAD chrX and chrY VCFs, the dense
chrM calls, `sex.tsv`):

```
cd $ENGINE && pixi run -e dev python scripts/ld/build_hgdp1kgp.py convert --chrom X --chrom Y --chrom MT
# --chrom and --panel are repeatable flags (append), not lists; with no --panel, all five panels. Its default
# --chrom is 1-22, X, Y and MT: name X, Y and MT to leave the autosomes alone. Also --jobs, --threads, --memory.
```

It writes `chr{X,Y,MT}.*` and, for Y and MT, `.keep` and `.conversion.json` under `$PGEN/<P>/`, only new files. Check
that each of `chrX.psam`, `chrY.keep` and `chrMT.keep` exists before building.

## OGL ids (15, to assign)

Free at 29 Nov 2026 (the highest in use is OGL-00018, a panel or import); **re-check `ls stores/ld` and
`resources/reference-resources` before running**, since another build may claim them first.

| panel | main | Y | MT |
|---|---|---|---|
| AFR | OGL-00019 | OGL-00020 | OGL-00021 |
| AMR | OGL-00022 | OGL-00023 | OGL-00024 |
| EAS | OGL-00025 | OGL-00026 | OGL-00027 |
| EUR | OGL-00028 | OGL-00029 | OGL-00030 |
| SAS | OGL-00031 | OGL-00032 | OGL-00033 |

## Before the run

From a clean checkout of this repository at the pinned engine (`opengwasdb.__file__` inside its `.pixi`; no
`PYTHONPATH`), and with plink2 not needed by the builds themselves. Existing Stores must not change; take the listing first:

```
set -euo pipefail
STORES=<this repository's checkout>
cd $STORES
export REF=/data/opengwasdb/ld-stores CHECKS=/data/opengwasdb/work/tmp/ldstores-xymt-check
mkdir -p $CHECKS
export EXCLUDE=.none NEW_OK='^hgdp1kgp-v2-[A-Z]+-xymt(/|$)'
source docs/ld-panel-ref-check.sh
ref_snapshot before
trap ref_after_check EXIT          # the after-check runs even when a step fails
```

The check lists every existing entry under `$REF` (`find -printf '%i %s %T@ %m %n %y %P'`) and requires each to keep its
inode, size, mtime, mode, link count and type. New entries may appear only under `hgdp1kgp-v2-<P>-xymt/`; a directory
that gains one may change its own size, mtime and link count. It hashes every file under 64 MB plus 200 larger files
chosen with a fixed seed. Its time is in "Time and disk" below.

## The commands, per panel

Per panel `P`, one `--out`, in this order (Y and MT need `<out>/main/`):

```
P=AFR; OUT=/data/opengwasdb/ld-stores/hgdp1kgp-v2-$P-xymt        # then AMR, EAS, EUR, SAS
cd $STORES
nohup pixi run ld-stores build --kind genotype_store --store main --panel $P --out $OUT --ld-id OGL-00019 \
    --pgen-root $PGEN --keep-root $KEEP --pcs-root $PCS --ld-stores-root $PINS > $OUT.main.log 2>&1
pixi run ld-stores build --kind genotype_store --store Y  --panel $P --out $OUT --ld-id OGL-00020 \
    --pgen-root $PGEN --keep-root $KEEP --pcs-root $PCS
pixi run ld-stores build --kind genotype_store --store MT --panel $P --out $OUT --ld-id OGL-00021 \
    --pgen-root $PGEN --keep-root $KEEP --pcs-root $PCS
```

(`mkdir -p` of `$OUT` is not needed; the build makes `$OUT/<store>/`. `--ld-stores-root` is for main alone and is refused with
Y and MT.) The ids per panel are those of the table. Each build stages its inputs read-only beside its Store, runs
`opengwasdb ld build --genotypes` then `opengwasdb ld validate` (8 threads), and writes
`stores/ld/<OGL id>/record.yaml` with its `rebuild`; a person then writes each record's `label`, `status`, `licence` and
`used_for`, regenerates the index, and commits. A rebuild of a Y or MT record needs its main Store at its recorded path.

After all fifteen, the trap checks `$REF` (the exit above). Expect `existing entries unchanged (N new entries, all at named paths)`.

## Time and disk

From OGL-00007 to 00011's records (`provenance.build.wall_seconds`, `measured`): **main** 0.15 to 0.3 h each (AMR 0.15,
AFR 0.28), about 5% more for X; Store 1.3 to 2.5 GB plus the staged copies of its inputs, 3.6 to 4.6 GB (AFR the
largest), so 5 to 7 GB a panel. **Y and MT** take seconds each (the real tiny test builds a Y Store in a few seconds) and
under 0.1 GB. In total about 1.5 h and about 30 GB for the five panels, on `/data/opengwasdb` (15 TB free). The check over `$REF=/data/opengwasdb/ld-stores` is the same cheap listing; its cost is dominated by the 200 sampled
large files (the ld-panel runbook measured 23.5 min for a 3.7 TB tree), so budget up to the same for each of its two snapshots.
