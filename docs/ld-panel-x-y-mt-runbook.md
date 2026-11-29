# Runbook: X, Y and MT in the HGDP+1kGP LD panels (opengwas/opengwasdb#428, #519)

The ordered steps of a real X/Y/MT regeneration. This is a document: nothing here has been run. Paths are the
production ones; `REF=/data/opengwasdb/reference/hgdp1kgp-hg38`, `KEEP=/data/opengwasdb/work/ogld/keep`
(the unrelated keep files, one `<A>.keep` per ancestry A in AFR, EAS, EUR, SAS). Run the tools with
`pixi run -e dev`, `PYTHONNOUSERSITE=1`, and plink2 and bcftools on `PATH`.

## Precondition

The engine pin has moved to a release that has `opengwasdb ld convert`, `ld mt-calls` and
`opengwasdb.ld.build.alleles` (ADR 0109; the engine's #519). Check with `opengwasdb ld convert --help`.
Until then step 4 cannot run, and the dev environment's `opengwasdb` lacks the subcommand.

## Steps

1. **Acquisition** (`tools/ld-panel/acquire_hgdp1kgp.py --cache $REF --chromosomes X Y`).
   - Inputs: gnomAD v3.1.2 HGDP+1kGP chrX and chrY VCFs and the sample metadata table.
   - Writes under `$REF/source/`: `gnomad.genomes.v3.1.2.hgdp_tgp.chr{X,Y}.vcf.bgz` (+ `.tbi`, `.complete`) and a
     **rewritten** `cohort_populations.tsv` (+ `.complete`), which now carries `sex_karyotype` and `sex`. A table
     without those columns is regenerated, not reused.
   - Cost: two large downloads (chrX is about 60 GB), hours; the table rewrite is seconds.
2. **Membership with sex** (`tools/ld-panel/make_membership.py --cohort $REF/source/cohort_populations.tsv --mapping
   <populations_to_superpop.tsv> --out $REF/members`).
   - Rewrites under `$REF/members/`: every `<A>.keep`, `membership.json`, and the new `<A>.sex` (`#IID SEX`, 1 male,
     2 female) and `<A>.males.keep`. It refuses a kept sample whose `sex` is not 1 or 2. Materialisation refuses an
     ancestry without `<A>.sex`.
   - The related `members/<A>.keep` is **not** what #428 builds from; `$KEEP` is (step 4 and 5).
   - Cost: seconds.
3. **Regions file** (`tools/ld-panel/make_non_autosomal_regions.py --map genetic_map_hg38_withX.txt.gz --out
   ld_regions_non_autosomal_hg38.tsv --merge $REF/ld_regions_hg38.tsv --ancestries AFR EAS EUR SAS`).
   - Rewrites `$REF/ld_regions_hg38.tsv` in place: autosomal rows verbatim, then each ancestry's X (PAR1, 85 non-PAR
     blocks, PAR2), Y and MT rows. The generator's output must hash to `1ad80ecf...02db`. Rerun
     `pin_production_regions.py` afterwards if the EUR rows are pinned from the production tree.
   - Cost: seconds.
4. **Materialisation of X, Y and MT**
   (`tools/ld-panel/materialize_reference.py --root $REF --members $KEEP --ancestries AFR EAS EUR SAS --chromosomes X Y MT`).
   - Precondition: the dense chrM VCF at `$REF/source/gnomad.genomes.v3.1.2.hgdp_tgp.chrM.dense.vcf.bgz` (written by
     the engine's `scripts/ld/export_mt_dense_vcf.py` from the sparse MatrixTable, with its sha256 recorded). Without it
     the run stops at once, naming the file.
   - X: plink2 with `--split-par hg38`, the count of non-PAR male heterozygous calls, `--set-invalid-haploid-missing`,
     `--merge-par`. Y: `opengwasdb ld convert Y` from the chrY VCF, `$KEEP/<A>.keep` and `members/<A>.sex`. MT:
     `opengwasdb ld mt-calls` once, then `opengwasdb ld convert MT` per ancestry. The engine's stamp is always checked
     and a current fileset is reused.
   - Writes under `$REF/pgen/<A>/`: `chrX.{pgen,pvar.zst,psam,complete,haploid_het.json}`,
     `chrY.*` and `chrMT.*` each with `.keep` (the effective keep), `.conversion.json` (the drops) and `.stamp.json`;
     and `$REF/derived/chrM.hardcalls.vcf.gz` (+ `.counts.json`).
   - Cost: X about an hour a chromosome-ancestry with 4 threads (the heterozygous count adds a text export of the
     males); Y about 70 s; MT minutes. Then it runs step 5 unless you stop it first.
5. **Blocks** (`tools/ld-panel/run_panels.py --genotype-root $REF/pgen --reference-root $REF/panel --regions
   $REF/ld_regions_hg38.tsv --members $KEEP --ancestries AFR EAS EUR SAS`).
   - It refuses a Y or MT fileset whose conversion record's keep (sha256) is not `$KEEP/<A>.keep`. Y and MT blocks are
     built from `chrY.keep`/`chrMT.keep` at the conversion's MAC floor (10), with complete variants only.
   - Writes `$REF/panel/<A>/{X,Y,MT}/<start>-<end>.{tsv,ldeig.npz,provenance.json}` (89 blocks per ancestry), then runs
     the orientation gate. Each Y and MT block's provenance carries `conversion`.
   - Cost: minutes per ancestry for the 89 new blocks (`--jobs` limits memory).
6. **Reference tables and measurement.** Rerun `tools/ld-panel/measure_panel.py` to refresh the panel's
   `n_variants`, `n_blocks` and `bytes`, then rebuild the panel's reference tables, so the X/Y/MT rows (indels
   included, spelt as the format version requires: reference first from 0.2.2) are present. This repo does not hold a
   named step for the table rebuild; the owner confirms its command before #428 runs it.
7. **AMR** (`tools/ld-panel/build_amr_panel.py`) builds X, Y and MT through the same engine conversion, from its
   frozen `AMR.keep`; it needs the dense chrM VCF too, and its preflight refuses a missing `AMR.sex` or
   `AMR.males.keep` before any plink2 pass.

## Check before the real run

`opengwasdb ld convert --help` works; `$KEEP/<A>.keep` exist; the dense chrM VCF exists; the sex file lists every kept
sample; `members/` was rewritten by step 2.
