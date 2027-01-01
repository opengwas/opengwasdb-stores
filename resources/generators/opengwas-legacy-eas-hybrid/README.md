# Legacy OpenGWAS studies: a source of OGS-00032's shared East Asian Hybrid

The Source Collection `opengwas-legacy-eas` (#647; ADR 0046, amended 29 December
2026) holds 51 legacy studies of East Asian ancestry: 40 from Biobank Japan (`bbj-a`)
and 11 from `ieu-a` and `ieu-b`. Each was lifted from its GRCh37 GWAS-VCF to a GRCh38
GWAS-SSF file. OGS-00032's other source is
[`../gwas-catalog-eas-hybrid/`](../gwas-catalog-eas-hybrid/).

Two of the 53 datasets are left out, because their associations are another's:
`ieu-a-1284` is `bbj-a-60`, and `ieu-b-71` is `ieu-b-70` (z correlation 1.0 over the
genome).

The files, tables and commands are those of
[`../opengwas-legacy-eur-hybrid/README.md`](../opengwas-legacy-eur-hybrid/README.md),
with `--config` naming this collection's config. `refresh` takes only an origin whose
`source-collection` file names this collection:

```sh
W=/data/opengwasdb/work/legacy-migration/eas-refresh-20261230/origin
K=resources/generators/opengwas-legacy-eas-hybrid/release-legacy-eas-hybrid.yaml
pixi run opengwas-legacy refresh --from $W --config $K
pixi run opengwas-legacy place-reviewed --from $W/reviewed-rows/legacy --config $K
```

## What was found and settled

| Studies | Fault | What was done |
|---|---|---|
| `ieu-b-5070` | the beta column holds the odds ratio, negated where alleles were swapped | `or_to_log_or` |
| `bbj-a-78` to `83` | smoking yes/no traits from a linear model on 0/1 | `linear_0_1`, with counts from the GWAS Catalog's entries for the same studies (`78`: the legacy record; `79`: 67,733 cases, where the Catalog prints 40 more); for `81` to `83` a case is a former smoker |
| `ieu-a-831` | no allele frequencies | filled from the EAS LD panel (OGL-00014); direction checked against GCST90018690 |
| `bbj-a-62`, `bbj-a-63` | the frequency column fits no ancestry (correlation with the EAS panel -0.08, 0.98 for the other 38) | set to `NA`, then filled from the EAS LD panel; direction checked against European studies of the same traits |
| `ieu-a-1021` | `n` is 2,469 on every row, and the study has 702 people | `sample-size-column-exclusions.tsv` |
| `ieu-b-5101` | the legacy counts (12,305 and 15,058) are not the file's | 14,004 cases and 16,757 controls, from the file and the paper |
| `ieu-b-5071` | the legacy record names Matoba 2019 and 72,655 people; the rows are Kanai 2021's (medRxiv, 10.1101/2021.09.03.21262975; `hum0197.v5`): pheweb.jp's `Smoking_CPD` gives the same effect, SE and P at five variants, one of them under the 1% frequency Matoba stopped at | recorded as Kanai 2021, 74,893 people, per SD |
| `ieu-b-5071`, `ieu-b-5101` | the only two files with an `info` column | `score-declarations.tsv`, so the 0.6 floor applies |
| `ieu-a-11`, `293`, `969` | Immunochip only | `not-imputed.json`, so completion leaves them as observed |
