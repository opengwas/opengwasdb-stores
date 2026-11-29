# Runbook: X, Y and MT in the HGDP+1kGP LD panels (opengwas/opengwasdb#428, #519)

The ordered steps of a real X/Y/MT regeneration. This is a document: nothing here has been run.

**#428 overwrites nothing.** It writes only new paths under `$REF`, and every file that exists stays byte-identical.
The current panels and their repairs keep reading the old files. The new panel goes to `$REF/panel-unrelated/`.

```
REF=/data/opengwasdb/reference/hgdp1kgp-hg38
KEEP=/data/opengwasdb/work/ogld/keep        # the unrelated keeps: <A>.keep for A in AFR EAS EUR SAS
STORES=<this repository's checkout>          # absolute paths below are from it
ENGINE=<an opengwasdb checkout at the pinned release>
MAP=/data/opengwasdb/reference/genetic-map/eagle-hapmap2-hg38/original/genetic_map_hg38_withX.txt.gz
MAPPING=$STORES/resources/reference-resources/hgdp1kgp-hg38-ld/populations_to_superpop.tsv
```

Run the stores tools with `cd $STORES; PYTHONNOUSERSITE=1 pixi run -e dev python tools/ld-panel/<tool>.py`; plink2
and bcftools on `PATH`.

## Step 0: preconditions, each a command that must succeed

```
opengwasdb ld convert --help >/dev/null                          # the pin has the engine's conversion
opengwasdb ld mt-calls --help >/dev/null
for A in AFR EAS EUR SAS; do test -s $KEEP/$A.keep || echo "missing $KEEP/$A.keep"; done
test -s $REF/source/gnomad.genomes.v3.1.2.hgdp_tgp.chrX.vcf.bgz && test -s $REF/source/gnomad.genomes.v3.1.2.hgdp_tgp.chrY.vcf.bgz
test -s $REF/source/gnomad.genomes.v3.1.2.hgdp_tgp.chrM.dense.vcf.bgz      # the dense chrM VCF: copy it first, as step 4 says
test ! -e $REF/panel-unrelated                                   # the new panel does not exist yet
```

Then take the before-listing, and arrange for the after-check to run however the regeneration ends. The check is
`docs/ld-panel-ref-check.sh` (the method of opengwasdb's Pan-UKB X runbook). It is **not** a `sha256sum` of everything
under `$REF`: that is 3.7 TB in 32,542 files, about 7.4 TB read across the two checks, and takes hours.

```
set -euo pipefail
cd $STORES
export REF CHECKS=/data/opengwasdb/work/tmp/ldpanel-ref-check
mkdir -p $CHECKS
source docs/ld-panel-ref-check.sh
ref_snapshot before
trap ref_after_check EXIT      # runs the after-check from here on, even when a step fails
```

- It lists every existing entry under `$REF`, excluding `panel-unrelated/`, with `find -printf '%i %s %T@ %m %n %y %P'`,
  before and after. **Every existing entry must be unchanged** (inode, size, mtime, mode, link count, type). New entries
  may appear only at the paths this runbook names (the check's `NEW_OK`); a directory that gains one may change its own
  size, mtime and link count.
- It hashes with sha256 every existing file under 64 MB (keeps, membership, regions, cohort tables, provenance) and
  about 200 larger files, the same 200 each time (awk `srand(519)`).
- It runs under `set -euo pipefail` and avoids SIGPIPE (`awk 'NR<=N'`, never `head`). Measured read-only on `$REF`:
  `ref_snapshot before` took 1,408 s (23.5 min) on 29 Nov 2026: 32,542 entries listed, 32,230 files hashed
  (the 32,030 under 64 MB and 200 sampled larger ones), 990,735,425,733 bytes (0.99 TB) read. The after-snapshot reads the same
  files, so the two checks cost about 47 min, against about 7.4 TB read by hashing everything.

## Steps

1. **Acquisition** (`acquire_hgdp1kgp.py --cache $REF/source --chromosomes X Y`). `--cache` is the `source/`
   directory itself, so both VCFs (and the metadata) are already there and nothing is downloaded again (minutes).
   - Writes (new): `$REF/source/cohort_populations.sexed.tsv` and `cohort_populations.sexed.tsv.complete`, which
     carry `sex_karyotype` and `sex`. The old `cohort_populations.tsv` is not touched.
   - Rewrites (same bytes, check): `<metadata>.complete`.
2. **Membership with sex** (`make_membership.py --cohort $REF/source/cohort_populations.sexed.tsv --mapping $MAPPING
   --out $REF/members`). Seconds.
   - Writes (new): `$REF/members/<A>.sex` (`#IID SEX`, 1 male, 2 female) and `$REF/members/<A>.males.keep`.
   - `members/<A>.keep` and `membership.json` are derived again; they must come out byte-identical, and the tool
     **refuses** if they would differ (it never rewrites them). The related `members/<A>.keep` is not what #428
     builds from; `$KEEP` is (steps 4 and 5).
3. **Regions file with X, Y and MT** (the new panel's own copy):
   ```
   mkdir -p $REF/panel-unrelated && cp $REF/ld_regions_hg38.tsv $REF/panel-unrelated/ld_regions_hg38.tsv
   make_non_autosomal_regions.py --map $MAP --out $REF/panel-unrelated/ld_regions_non_autosomal_hg38.tsv \
       --merge $REF/panel-unrelated/ld_regions_hg38.tsv --ancestries AFR EAS EUR SAS
   sha256sum $REF/panel-unrelated/ld_regions_non_autosomal_hg38.tsv   # must be 1ad80ecf5b190da121a77c77f0efe4391453b690233344b9f938c14773a702db
   ```
   - Writes (new): `panel-unrelated/ld_regions_hg38.tsv` (autosomal rows verbatim, then each ancestry's X, Y, MT
     rows) and `panel-unrelated/ld_regions_non_autosomal_hg38.tsv`. `$REF/ld_regions_hg38.tsv` is not touched.
   - Seconds.
4. **Materialisation and blocks**
   ```
   materialize_reference.py --root $REF --members $KEEP --ancestries AFR EAS EUR SAS --chromosomes X Y MT \
       --panel-dir $REF/panel-unrelated --regions $REF/panel-unrelated/ld_regions_hg38.tsv --plink2 plink2
   ```
   - **Dense chrM VCF** (before this step; it is not downloaded, so materialisation stops at once, naming the file,
     if it is missing). Its source is stage 3's export, already made from the sparse MatrixTable's chrM partition.
     Copy it with its index and write a `provenance.json` beside it in the format of the other `source/` files
     (`<file>.provenance.json`: file, source, UTC time, bytes, sha256, who asked):
     ```
     S=/data/opengwasdb/work/orchestrate/opengwasdb-367/scratch/519/mt-calls
     D=$REF/source/gnomad.genomes.v3.1.2.hgdp_tgp.chrM.dense.vcf.bgz
     cp -n $S/chrM.dense.vcf.bgz $D && cp -n $S/chrM.dense.vcf.bgz.tbi $D.tbi
     test "$(sha256sum $D | cut -d' ' -f1)" = 8c5c621f94b881495ccfdd660963e9204d1b0bf8e7583bff84dbe20053674594
     python3 - <<'PY'
     import json, os, datetime
     d = os.environ["D"]
     json.dump({"file": os.path.basename(d),
                "source": "gnomAD v3.1.2 HGDP+1kGP sparse MatrixTable, chrM partition "
                          "(source/gnomad.genomes.v3.1.2.hgdp_1kg_subset_sparse.chrM-partition.mt)",
                "export_command": "scripts/ld/export_mt_dense_vcf.py <chrM partition .mt> <out.vcf.bgz> <tmp dir> "
                                  "(Hail); log: /data/opengwasdb/work/orchestrate/opengwasdb-367/scratch/519/mt-calls/export.log",
                "copied_from": "/data/opengwasdb/work/orchestrate/opengwasdb-367/scratch/519/mt-calls/chrM.dense.vcf.bgz",
                "created_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "bytes": os.path.getsize(d),
                "sha256": "8c5c621f94b881495ccfdd660963e9204d1b0bf8e7583bff84dbe20053674594",
                "requested_by": "owner ruling on opengwas/opengwasdb#519"},
               open(d + ".provenance.json", "w"), indent=1)
     PY
     ```
     (`export D` first.) Re-running the engine's `export_mt_dense_vcf.py` (Hail) is the fallback, not the default.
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
5. **Indel-reference table**, per ancestry, from `$ENGINE` (an opengwasdb checkout at the pinned release):
   ```
   cd $ENGINE
   for A in AFR EAS EUR SAS; do
     pixi run -e dev python scripts/build_panel_indel_reference.py $REF/panel-unrelated/$A \
         --pvar "$REF/pgen/*/chr*.pvar.zst" --pvar "$REF/pgen/*/chr*.pvar" \
         --finngen /data/opengwasdb/raw/finngen-r13-10/finngen_R13_BMI_IRN.gz
   done
   ```
   Y and MT are plain `.pvar`, hence the second glob. Writes (new): `panel-unrelated/<A>/indel_reference.tsv.gz`
   (+ `.tbi`) and `indel_reference.json`; the script refuses where either exists. Minutes.
6. **Measurement.** `measure_panel.py` on `$REF/panel-unrelated` for the resource's `n_variants`, `n_blocks` and
   `bytes`. Seconds to minutes.
7. **AMR** (`build_amr_panel.py`) builds X, Y and MT through the same engine conversion from its frozen `AMR.keep`
   (it needs `source/cohort_populations.sexed.tsv` and the dense chrM VCF too). Its preflight refuses a missing
   `AMR.sex` or `AMR.males.keep`, or a missing dense VCF, before any conversion. It writes only under its own `--out`.

## After the run

The `trap ref_after_check EXIT` of step 0 runs the after-check, and prints `existing entries unchanged (N new entries,
all at named paths)`, or names each change in `$CHECKS/compare.txt` and exits 1. New paths are exactly those named
above: nothing under `$REF` outside `panel-unrelated/`, `source/cohort_populations.sexed.tsv*`, the dense chrM VCF with its
`.tbi` and `.provenance.json` under `source/`, `members/<A>.{sex,males.keep}`, `pgen/<A>/chr{X,Y,MT}.*` and `derived/`.
