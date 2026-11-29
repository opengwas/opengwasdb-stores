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
test -s $REF/source/gnomad.genomes.v3.1.2.hgdp_tgp.chrM.dense.vcf.bgz      # the dense chrM VCF (see step 4)
test ! -e $REF/panel-unrelated                                   # the new panel does not exist yet
```

Then record every existing file's hash (excluding `panel-unrelated/`), and check it after each step and at the end:

```
cd $REF && find . -path ./panel-unrelated -prune -o -type f -print0 | xargs -0 sha256sum > /data/opengwasdb/work/tmp/ldpanel-before.sha256
cd $REF && sha256sum --quiet -c /data/opengwasdb/work/tmp/ldpanel-before.sha256 && echo "existing files unchanged"
```

`sha256sum -c` fails on any existing file that changed or went missing; new files do not matter to it.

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
   - **Dense chrM VCF.** Before this step place `$REF/source/gnomad.genomes.v3.1.2.hgdp_tgp.chrM.dense.vcf.bgz`,
     written by the engine's `scripts/ld/export_mt_dense_vcf.py` (Hail) from the sparse MatrixTable; record its sha256.
     Without it the run stops at once, naming the file.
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
   - **Known:** the engine's `mt-calls` writes a gzip with the current mtime, so MT's calls hash changes every run and
     MT's stamp never matches: MT is converted again on every run. This is being fixed in the engine, not here.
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

Run the `sha256sum --quiet -c` check of step 0 again: every existing file must be unchanged. New paths are exactly
those named above: nothing under `$REF` outside `panel-unrelated/`, `source/cohort_populations.sexed.tsv*`,
`members/<A>.{sex,males.keep}`, `pgen/<A>/chr{X,Y,MT}.*` and `derived/` should be new
(`find $REF -newer /data/opengwasdb/work/tmp/ldpanel-before.sha256 -type f` lists them).
