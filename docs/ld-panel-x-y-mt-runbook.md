# Runbook: X, Y and MT in the HGDP+1kGP LD panels (opengwas/opengwasdb#428, #519)

Run R1 after the owner approves the command, host, budget and output paths. The earlier autosomal approval covered a
smaller run. R1 panel regeneration can precede #462 under the [29 November clarification](https://github.com/opengwas/opengwasdb/issues/428#issuecomment-7256121319).

**#428 overwrites nothing.** It writes only new paths under `$REF`, and every file that exists stays byte-identical.
The current panels and their repairs keep reading the old files. The new panel goes to `$REF/panel-unrelated/`.

**It takes no OGL id.** `panel-unrelated/` is a reference directory, not a registered resource: its identity is the panel
digest the engine records with every completion that reads it (opengwasdb#327, `completion.ld_panel_digest`, `docs/runtime.md`).
OGL ids are for the Genotype Stores of R2 (`docs/ld-stores-x-y-mt-runbook.md`), and are assigned there, at approval time.

**Autosomes remain the default** for LD acquisition, materialisation and AMR builds. Name X, Y or MT explicitly where
supported. Acquisition takes X and Y from the per-chromosome VCFs and writes the sexed cohort table when either is named.
AMR builds now require an explicit `--out` outside the former OGL-00017 (`hgdp1kgp-hg38-amr-ld`). The published panels continue to use their original regions
files. Step 3 adds the 104 X, Y and MT rows per ancestry to a separate copy of the regions table.

## Step 0 · Prepare the dense chrM VCF and take the reference snapshot

Set `STORES` to the absolute path of this checkout and `ENGINE` to the absolute path of an opengwasdb checkout at
the pinned release. Run the blocks in one Bash session. Choose a scratch `CHECKS` directory on the same filesystem as
`REF` and retain it through any stops. The dense VCF came from stage 3's Hail export of the gnomAD chrM MatrixTable
partition. The engine's `scripts/ld/export_mt_dense_vcf.py` can regenerate the export if needed.

```bash
set -euo pipefail
: "${STORES:?set STORES to the absolute path of this checkout}"
: "${ENGINE:?set ENGINE to the absolute path of the pinned engine checkout}"
export REF=/data/opengwasdb/reference/hgdp1kgp-hg38
export CHECKS=${CHECKS:-/data/opengwasdb/work/tmp/ldpanel-ref-check}
KEEP=/data/opengwasdb/work/ogld/keep
MAP=/data/opengwasdb/reference/genetic-map/eagle-hapmap2-hg38/original/genetic_map_hg38_withX.txt.gz
MAPPING=$STORES/resources/reference-resources/hgdp1kgp-hg38-ld/populations_to_superpop.tsv
S=/data/opengwasdb/work/orchestrate/opengwasdb-367/scratch/519/mt-calls
D=$REF/source/gnomad.genomes.v3.1.2.hgdp_tgp.chrM.dense.vcf.bgz
DENSE_SHA=8c5c621f94b881495ccfdd660963e9204d1b0bf8e7583bff84dbe20053674594
export EXCLUDE=panel-unrelated
unset NEW_OK
mkdir -p "$CHECKS"
cd "$STORES"
source docs/ld-panel-ref-check.sh
ld_panel() {
  local tool=$1
  shift
  PYTHONNOUSERSITE=1 pixi run --locked -e dev python "tools/ld-panel/$tool.py" "$@"
}

need_file() {
  if [[ ! -s $1 ]]; then echo "Missing or empty: $1" >&2; return 1; fi
}

case ${R1_MODE:-start} in
  start)
    test ! -e "$CHECKS/before.ready" && test ! -e "$REF/panel-unrelated" && test ! -L "$REF/panel-unrelated" ||
      { echo "R1 already started. Use the original CHECKS directory and R1_MODE=resume." >&2; exit 1; }
    ;;
  resume)
    for path in before.ready before.find before.sha256 hashed.list; do need_file "$CHECKS/$path"; done
    trap ref_after_check EXIT
    ;;
  *) echo "R1_MODE must be start or resume" >&2; exit 1 ;;
esac

for A in AFR EAS EUR SAS; do need_file "$KEEP/$A.keep"; done
for cached in cohort_populations.tsv gnomad.genomes.v3.1.2.hgdp_1kg_subset_sample_meta.tsv.bgz; do
  need_file "$REF/source/$cached"
  need_file "$REF/source/$cached.complete"
done
for C in X Y; do
  vcf=$REF/source/gnomad.genomes.v3.1.2.hgdp_tgp.chr$C.vcf.bgz
  need_file "$vcf"
  need_file "$vcf.tbi"
  need_file "$vcf.complete"
  need_file "$vcf.tbi.complete"
  test "$(pixi run --locked -e dev tabix -l "$vcf")" = "chr$C"
done
pixi run --locked -e dev opengwasdb ld convert --help >/dev/null
pixi run --locked -e dev opengwasdb ld mt-calls --help >/dev/null

if [[ ${R1_MODE:-start} == start ]]; then
  need_file "$S/chrM.dense.vcf.bgz"
  need_file "$S/chrM.dense.vcf.bgz.tbi"
  (
    stage=$(mktemp -d "$CHECKS/chrM.XXXXXX")
    trap 'rm -r -- "$stage"' EXIT
    install_once() {
      if [[ ! -e $2 ]]; then ln -T -- "$1" "$2"; fi
    }
    cp -- "$S/chrM.dense.vcf.bgz" "$stage/chrM"
    cp -- "$S/chrM.dense.vcf.bgz.tbi" "$stage/chrM.tbi"
    sha256sum --check <<< "$DENSE_SHA  $stage/chrM"
    install_once "$stage/chrM" "$D"
    install_once "$stage/chrM.tbi" "$D.tbi"
    cmp -- "$stage/chrM.tbi" "$D.tbi"
    python3 - "$D" "$S" "$DENSE_SHA" > "$stage/provenance.json" <<'PY'
import json, sys
from datetime import datetime, timezone
from pathlib import Path

dest, source, sha256 = sys.argv[1:]
dest, source = Path(dest), Path(source)
print(json.dumps({
    "file": dest.name,
    "source": "gnomAD v3.1.2 HGDP+1kGP sparse MatrixTable, chrM partition",
    "export_command": "scripts/ld/export_mt_dense_vcf.py <chrM partition .mt> <out.vcf.bgz> <tmp dir>",
    "export_log": str(source / "export.log"),
    "copied_from": str(source / "chrM.dense.vcf.bgz"),
    "created_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "bytes": dest.stat().st_size,
    "sha256": sha256,
    "requested_by": "owner ruling on opengwas/opengwasdb#519",
}, indent=1))
PY
    install_once "$stage/provenance.json" "$D.provenance.json"
  )
fi
need_file "$D"
need_file "$D.tbi"
need_file "$D.provenance.json"
sha256sum --check <<< "$DENSE_SHA  $D"
test "$(pixi run --locked -e dev tabix -l "$D")" = chrM
if [[ ${R1_MODE:-start} == start ]]; then
  ref_snapshot before
  printf '%s\n' complete > "$CHECKS/before.ready"
  trap ref_after_check EXIT
fi
```

The first run installs the VCF, index and provenance before the snapshot. Each is installed from a finished scratch
file without replacing any existing entry. A resume checks the established inputs and uses the first before-snapshot.

The check lists every entry under `$REF`. It records `panel-unrelated/` itself and skips its contents. The root and the
directories above new entries may change size, mtime and link count. Existing files and all other metadata are checked
against the before-snapshot. New entries must be at paths named by `NEW_OK` or be the `panel-unrelated/` directory.

The check hashes every existing file selected by `find -size -64M` and samples up to 200 of the remaining files using a fixed seed. On
29 Nov 2026 it listed 32,542 entries and hashed 32,230 files (0.99 TB). The before-snapshot took 1,408 seconds (23.5
minutes). Budget about 47 minutes for both snapshots. The exit trap also runs after a failed step.

## Steps

1. **Acquisition** (`ld_panel acquire_hgdp1kgp --cache "$REF/source" --chromosomes X Y`; naming X and Y writes the sexed table). `--cache` is the `source/`
   directory itself, so both VCFs (and the metadata) are already there and nothing is downloaded again (minutes).
   - Writes (new): `$REF/source/cohort_populations.sexed.tsv` and `cohort_populations.sexed.tsv.complete`, which
     carry `sex_karyotype` and `sex`. The old `cohort_populations.tsv` is not touched.
   - Rewrites nothing: a `.complete` marker that holds the bytes it would get is left alone, mtime and all.
2. **Membership with sex** (`ld_panel make_membership --cohort "$REF/source/cohort_populations.sexed.tsv" --mapping "$MAPPING" --out "$REF/members" --chromosomes X Y`). Seconds. With X or Y named it refuses a cohort table that has no `sex` column.
   - Writes (new): `$REF/members/<A>.sex` (`#IID SEX`, 1 male, 2 female) and `$REF/members/<A>.males.keep`.
   - `members/<A>.keep` and `membership.json` are derived again; they must come out byte-identical and are then left
     alone (mtime and all), and the tool **refuses** if they would differ (it never rewrites them). The related `members/<A>.keep` is not what #428
     builds from; `$KEEP` is (steps 4 and 5).
3. **Regions file with X, Y and MT.** Generate and verify both files in scratch first. Compare both every time this
   step runs. An interruption between the two copies is repaired on the next run.
   ```bash
   (
     stage=$(mktemp -d "$CHECKS/regions.XXXXXX")
     trap 'rm -r -- "$stage"' EXIT
     cp -- "$REF/ld_regions_hg38.tsv" "$stage/ld_regions_hg38.tsv"
     ld_panel make_non_autosomal_regions --map "$MAP" --out "$stage/ld_regions_non_autosomal_hg38.tsv" \
         --merge "$stage/ld_regions_hg38.tsv" --ancestries AFR EAS EUR SAS
     sha256sum --check <<< "79009f45c1800f45351bd2576a09a9801619de61221c9d5ed65b21a2c6ac8716  $stage/ld_regions_non_autosomal_hg38.tsv"
     mkdir -p "$REF/panel-unrelated"
     for file in ld_regions_non_autosomal_hg38.tsv ld_regions_hg38.tsv; do
       target=$REF/panel-unrelated/$file
       if ! cmp -s -- "$stage/$file" "$target"; then
         mv -fT -- "$stage/$file" "$target"
       fi
       test -s "$target"
     done
   )
   ```
   The merged table contains the reference's autosomal regions and each ancestry's X, Y and MT rows. Allow seconds.
4. **Materialisation and blocks**
   ```
   ld_panel materialize_reference --root "$REF" --members "$KEEP" --ancestries AFR EAS EUR SAS --chromosomes X Y MT \
       --panel-dir "$REF/panel-unrelated" --regions "$REF/panel-unrelated/ld_regions_hg38.tsv" --plink2 plink2
   ```
   - **Dense chrM VCF**: copied in step 0. If it is missing, materialisation stops at once, naming the file; it never waits for it.
   - X: plink2 `--split-par hg38`, the count of non-PAR male heterozygous calls, `--set-invalid-haploid-missing`,
     `--merge-par`, from `$KEEP/<A>.keep` and `members/<A>.sex`. Y: `opengwasdb ld convert Y` from the chrY VCF,
     `$KEEP/<A>.keep` and `members/<A>.sex`. MT: `opengwasdb ld mt-calls` once, then `opengwasdb ld convert MT` per
     ancestry. The engine's stamp is always checked and a current fileset reused.
   - Writes (new): `$REF/pgen/<A>/chrX.{pgen,pvar.zst,psam,complete,haploid_het.json}` and `chrY.*`, `chrMT.*`
     (each with `.keep`, `.conversion.json`, `.stamp.json`, logs); `$REF/derived/chrM.hardcalls.vcf.gz` and
     `.counts.json`. The autosomes' `pgen/<A>/chrN.*` already exist and are skipped, not rewritten.
   - It then runs `run_panels` into `$REF/panel-unrelated/` with `--members $KEEP`: it refuses a Y or MT fileset
     whose conversion record's keep (sha256) is not `$KEEP/<A>.keep`, builds every ancestry's blocks (autosomal
     ones from `$KEEP/<A>.keep` over the existing pgen, X from `$KEEP/<A>.keep`, Y and MT from the conversion's
     `<prefix>.keep`), and runs the orientation gate. Writes (new): `panel-unrelated/<A>/<chr>/<start>-<end>.{tsv,ldeig.npz,provenance.json}`,
     `failures.tsv`.
   - Cost: X about an hour per chromosome and ancestry with 4 threads (the heterozygous count adds a text export of
     the males); Y about 70 s; MT minutes; blocks minutes to an hour per ancestry (`--jobs` limits memory).
   - `mt-calls` is deterministic (the engine's `98a02d7a`): the same dense VCF gives the same bytes, so MT's fileset is
     reused by its stamp. A hard-call file written before that fix is converted once more.
5. **Indel-reference table**, per ancestry, from the pinned engine checkout. A completed output has a readable
   table, its tabix index, and a provenance document naming that table and its SHA-256. The index must reproduce all
   table rows. An interrupted fileset is moved to scratch before retry so the engine can start with empty output paths.
   ```bash
   (
     cd "$ENGINE"
     verify_indels() {
       pixi run --locked -e dev python - "$1" <<'PY'
   import gzip, hashlib, json, sys
   from itertools import zip_longest
   from pathlib import Path

   import pysam

   panel = Path(sys.argv[1])
   table = panel / "indel_reference.tsv.gz"
   provenance = json.loads((panel / "indel_reference.json").read_text())
   if provenance["panel"] != str(panel) or provenance["table"] != table.name:
       raise SystemExit(f"{panel}: indel reference provenance names a different output")
   with table.open("rb") as handle:
       if hashlib.file_digest(handle, "sha256").hexdigest() != provenance["table_sha256"]:
           raise SystemExit(f"{table}: SHA-256 differs from provenance")
   with gzip.open(table, "rt") as source, pysam.TabixFile(str(table), index=f"{table}.tbi") as indexed:
       rows = (line.rstrip("\n") for line in source if not line.startswith("#"))
       indexed_rows = (line for chrom in indexed.contigs for line in indexed.fetch(chrom))
       if any(row != indexed_row for row, indexed_row in zip_longest(rows, indexed_rows)):
           raise SystemExit(f"{table}.tbi: indexed rows differ from the table")
   PY
     }
     for A in AFR EAS EUR SAS; do
       panel=$REF/panel-unrelated/$A
       table=$panel/indel_reference.tsv.gz
       index=$table.tbi
       provenance=$panel/indel_reference.json
       if [[ -e $table || -e $index || -e $provenance ]]; then
         if [[ -s $table && -s $index && -s $provenance ]] && verify_indels "$panel"; then
           continue
         fi
         interrupted=$(mktemp -d "$CHECKS/indels-$A.XXXXXX")
         for file in "$table" "$index" "$provenance"; do
           if [[ -e $file ]]; then mv -- "$file" "$interrupted/"; fi
         done
         echo "Saved the interrupted $A indel reference in $interrupted" >&2
       fi
       pixi run --locked -e dev python scripts/build_panel_indel_reference.py "$panel" \
           --pvar "$REF/pgen/*/chr*.pvar.zst" --pvar "$REF/pgen/*/chr*.pvar" \
           --finngen /data/opengwasdb/raw/finngen-r13-10/finngen_R13_BMI_IRN.gz
       verify_indels "$panel"
     done
   )
   ```
   Y and MT use plain `.pvar` files, hence the second glob. Allow minutes.
6. **Measurement.** Run `ld_panel measure_panel "$REF/panel-unrelated/"{AFR,EAS,EUR,SAS}` for each ancestry's
   `n_variants`, `n_blocks` and `bytes`. Allow seconds to minutes.
7. **AMR** (`build_amr_panel.py`), X, Y and MT only, to a **new** `--out`. Supply `--out` on every invocation. The tool refuses any output at or inside the published AMR panel's directory (formerly OGL-00017). It builds X, Y and MT through the same engine conversion from its frozen `AMR.keep` (it needs
   `source/cohort_populations.sexed.tsv`, written in step 1, and the dense chrM VCF), reading the X, Y and MT rows from
   `ld_regions_non_autosomal_hg38.tsv` (`--non-autosomal`):
   ```
   cd "$STORES"
   PYTHONNOUSERSITE=1 taskset -c 0-15 pixi run --locked -e dev python tools/ld-panel/build_amr_panel.py \
       --reference-root "$REF" --out /data/opengwasdb/reference/hgdp1kgp-hg38-amr-xymt --chromosomes X Y MT
   ```
   Its preflight refuses a missing `AMR.sex` or `AMR.males.keep`, or a missing dense VCF, before any conversion. It writes
   only under its own `--out`, a sibling of `$REF` that the check does not cover. Its `summary.json` declares the 1,357
   autosomal blocks too and reports them not built: they are the former OGL-00017's, which stays the AMR autosomal panel. The pilot's
   calibration blocks are all autosomal, so no held-out calibration runs for these chromosomes. A complete new AMR panel
   (`--chromosomes` naming 1-22 as well) is a rebuild of the former OGL-00017's 22 GB and about 5 hours (its first run ran from
   18:32 to 23:16 UTC on 22 Oct 2026): not part of this regeneration.

## Resuming after a stop

Open a Bash session with the original `CHECKS` path and set `R1_MODE=resume` before running step 0. It checks the
original before-snapshot and installs its exit trap. If the first snapshot itself was interrupted, `before.ready` is
absent. Finish step 0 in start mode before any build steps have run.

Repeat steps 1–7 with the original arguments. Acquisition and membership leave identical files in place. Step 3 checks
both regions files before proceeding. Step 4 checks the completed conversions and reuses valid blocks. Step 5 verifies
all three indel outputs per ancestry and retries interrupted filesets. Rerun step 7 with the original AMR output path
to reuse its completed conversions and blocks.

## Time and disk

About **5 hours and 175 GB** of new files, estimated from earlier runs. The autosomal blocks of `panel-unrelated/`
are rebuilt from `$KEEP/<A>.keep` over the existing pgens (step 4's `run_panels`), as the approved R1 estimate covered
(2.5 hours, under 170 GB: `panel/` holds 164 GB now). X, Y and MT add about 1 hour of conversions and up to an hour of
blocks per ancestry, and under 10 GB. The two checks are 24 and 24 minutes (above). Steps 1 to 3, 5, 6 and 7 are minutes.
The `source/` additions are the dense chrM VCF with its index and `provenance.json`.

## After the run

The `trap ref_after_check EXIT` set after step 0 runs the after-check, and prints `existing entries unchanged (N new entries,
all at named paths)`, or names each change in `$CHECKS/compare.txt` and exits 1. New paths are exactly those named
above: nothing under `$REF` outside `panel-unrelated/`, `source/cohort_populations.sexed.tsv*`, `members/<A>.{sex,males.keep}`,
`pgen/<A>/chr{X,Y,MT}.*` and `derived/`. (The dense chrM VCF and its `.tbi` and `.provenance.json` were copied in step 0,
before the before-listing, so they are existing entries to the check, and must not change.) `$REF` itself and the directories
that gained entries change size, mtime and link count, and the check allows that.
