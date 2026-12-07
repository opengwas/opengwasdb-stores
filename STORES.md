# OpenGWASDB Store Releases

Generated master list of Store Releases in this registry.

> Generated from Release Bundles in `stores/`. Do not edit by hand; regenerate with `pixi run index`.

| Store ID | Label | Trial | Layout | Completion | Status | Format | Analyses (admitted) | Excluded | Variants | Associations | Clumps | Validated |
|:---|:---|:---|:---|:---|:---|:---|:---|---:|---:|---:|:---|:---|
| `OGS-00001` | pilot-10 | true | ragged | reference_completed | built | 0.3.0 | 10 | 0 | 118,103 | 118,100 | - | passed |
| `OGS-00002` | pilot-10-completed | true | ragged | reference_completed | superseded | 0.2.0 | 10 | 0 | 123,895 | 123,892 | - | passed |
| `OGS-00003` | r13-pilot-20 | true | dense | observed_only | built | 0.3.0 | 10 | 0 | 21,327,043 | - | - | passed |
| `OGS-00004` | eur-hybrid-pilot-10 | true | hybrid | observed_only | built | 0.2.2 | 9 | 1 | 23,726,262 | - | - | passed |
| `OGS-00005` | eur-hybrid-quant-pilot-10 | true | hybrid | observed_only | validated | 0.2.2 | 10 | 0 | 18,483,436 | - | - | passed_with_warnings |
| `OGS-00006` | 2023-chen-full-european | false | ragged | observed_only | validated | 0.4.0 | 1,400 | 0 | 11,491,840 | 55,288,391 | - | passed_with_warnings |
| `OGS-00007` | 2018-sun-pilot-10 | true | ragged | observed_only | built | 0.3.0 | 10 | 0 | 159,816 | 189,448 | - | passed |
| `OGS-00008` | ukb-b-pilot-10 | true | dense | observed_only | candidate | - | 10 | 0 | - | - | - | - |
| `OGS-00009` | ukb-b-full | false | dense | observed_only | validated | 0.4.0 | 2,514 | 0 | 9,846,080 | - | - | passed |
| `OGS-00011` | eur-hybrid-full | false | hybrid | observed_only | validated | 0.4.0 | 3,317 | 1,645 | 47,154,717 | - | - | passed_with_warnings |
| `OGS-00012` | mvp-phs002453-eur | false | dense | observed_only | validated | 0.4.0 | 1,669 | 0 | 19,102,517 | - | - | passed |
| `OGS-00013` | mvp-phs002453-afr | false | dense | observed_only | validated | 0.4.0 | 1,368 | 0 | 35,408,666 | - | - | passed |
| `OGS-00014` | mvp-phs002453-amr | false | dense | observed_only | validated | 0.4.0 | 1,053 | 0 | 26,480,114 | - | - | passed |
| `OGS-00015` | mvp-phs002453-eas | false | dense | observed_only | validated | 0.4.0 | 241 | 0 | 8,722,878 | - | - | passed |
| `OGS-00016` | mvp-phs002453-meta-observed-only | false | dense | observed_only | validated | 0.4.0 | 1,691 | 0 | 26,537,156 | - | - | passed |
| `OGS-00017` | r13-full | false | dense | observed_only | validated | 0.4.0 | 2,754 | 0 | 21,327,043 | - | - | passed |
| `OGS-00022` | eur-hybrid-pilot-10-completed | true | hybrid | reference_completed | withdrawn | - | 9 | 1 | - | - | - | passed |
| `OGS-00023` | eur-hybrid-quant-pilot-10-completed | true | hybrid | reference_completed | withdrawn | - | 10 | 0 | - | - | - | passed |
| `OGS-00024` | 2023-chen-full-african | false | ragged | observed_only | validated | 0.4.0 | 1,034 | 0 | 6,755,355 | 30,640,279 | - | passed_with_warnings |
| `OGS-00025` | 2023-chen-full-east-asian | false | ragged | observed_only | validated | 0.4.0 | 1,038 | 0 | 1,129,442 | 7,086,100 | - | passed_with_warnings |
| `OGS-00026` | 2023-chen-full-south-asian | false | ragged | observed_only | validated | 0.4.0 | 971 | 0 | 1,283,165 | 6,391,106 | - | passed_with_warnings |
| `OGS-00027` | eqtlgen-full | false | ragged | observed_only | validated | 0.4.0 | 19,250 | 0 | 8,924,994 | 127,040,133 | - | passed |
| `OGS-00032` | eas-hybrid-full | false | hybrid | observed_only | validated | 0.4.0 | 369 | 340 | 17,876,975 | - | - | passed_with_warnings |
| `OGS-00033` | afr-hybrid-full | false | hybrid | observed_only | validated | 0.4.0 | 193 | 165 | 34,437,070 | - | - | passed_with_warnings |

## Derived membership summaries

Every value below is derived from the Release Bundle's `analyses.tsv`; `NA` means the column is absent or has an empty value.

| Store ID | Author | Publication PMID | Tissue | Context | Population | Sample size | Download source |
|:---|:---|:---|:---|:---|:---|:---|:---|
| `OGS-00001` | NA | NA | whole_blood | NA | NA | NA | NA |
| `OGS-00002` | NA | NA | whole_blood | NA | NA | NA | NA |
| `OGS-00003` | NA | NA | NA | NA | EUR | 362216-500186 | https://storage.googleapis.com/finngen-public-data-r13/summary_stats/ |
| `OGS-00004` | mixed (8) | mixed (8) | NA | NA | EUR | 6753-482730 | http://ftp.ebi.ac.uk/pub/databases/gwas/summary_statistics/ |
| `OGS-00005` | mixed (8) | mixed (8) | NA | NA | EUR | 511-300447 | http://ftp.ebi.ac.uk/pub/databases/gwas/summary_statistics/ |
| `OGS-00006` | Chen Y | 36635386 | plasma | metabolomics | EUR | 3441-8299 | http://ftp.ebi.ac.uk/pub/databases/gwas/summary_statistics/ |
| `OGS-00007` | Sun BB | 29875488 | plasma | SomaScan | EUR | 3301 | http://ftp.ebi.ac.uk/pub/databases/gwas/summary_statistics/ |
| `OGS-00008` | Ben Elsworth | NA | NA | NA | EUR | 352094-462933 | NA |
| `OGS-00009` | Ben Elsworth | NA | NA | NA | EUR | 10339-463010 | NA |
| `OGS-00011` | mixed (689) | mixed (790) | NA | NA | NA | 15-2733380 | https://ftp.ebi.ac.uk/pub/databases/gwas/summary_statistics/ |
| `OGS-00012` | NA | NA | NA | NA | EUR | 5266-451195 | NA |
| `OGS-00013` | NA | NA | NA | NA | AFR | 3435-121774 | NA |
| `OGS-00014` | NA | NA | NA | NA | NA | 1454-59807 | NA |
| `OGS-00015` | NA | NA | NA | NA | EAS | 2291-6665 | NA |
| `OGS-00016` | NA | NA | NA | NA | NA | 5954-636153 | NA |
| `OGS-00017` | NA | NA | NA | NA | NA | 68562-500186 | https://storage.googleapis.com/finngen-public-data-r13/summary_stats/ |
| `OGS-00022` | mixed (8) | mixed (8) | NA | NA | EUR | 6753-482730 | http://ftp.ebi.ac.uk/pub/databases/gwas/summary_statistics/ |
| `OGS-00023` | mixed (8) | mixed (8) | NA | NA | EUR | 511-300447 | http://ftp.ebi.ac.uk/pub/databases/gwas/summary_statistics/ |
| `OGS-00024` | Chen Y | 36635386 | plasma | metabolomics | AFR | 30-60 | http://ftp.ebi.ac.uk/pub/databases/gwas/summary_statistics/ |
| `OGS-00025` | Chen Y | 36635386 | plasma | metabolomics | EAS | 51-104 | http://ftp.ebi.ac.uk/pub/databases/gwas/summary_statistics/ |
| `OGS-00026` | Chen Y | 36635386 | plasma | metabolomics | SAS | 56-108 | http://ftp.ebi.ac.uk/pub/databases/gwas/summary_statistics/ |
| `OGS-00027` | Võsa | 34475573 | whole_blood | NA | EUR | 232-31684 | https://eqtlgen.org/cis-eqtls.html |
| `OGS-00032` | mixed (105) | mixed (109) | NA | NA | NA | 84-433540 | http://ftp.ebi.ac.uk/pub/databases/gwas/summary_statistics/ |
| `OGS-00033` | mixed (75) | mixed (76) | NA | NA | NA | 87-210093 | http://ftp.ebi.ac.uk/pub/databases/gwas/summary_statistics/ |

## Tolerated gaps

These bundles pass the Release Bundle gate only because a named exemption tolerates a known gap. A required Analysis value that is unavailable is left blank rather than fabricated (issue #134); an Analysis named with eQTLGen's `<probe>::<tissue>` id keeps it, because an accepted bundle is not edited (issue #319). The tolerance is the visible remainder, not a clean pass.

| Store ID | Tolerated gap |
|:---|:---|
| `OGS-00001` | 10 analysis_id values containing ':' (tolerated under #319) |
| `OGS-00001` | 70 blank required Analysis values (tolerated under #134) |
| `OGS-00002` | 10 analysis_id values containing ':' (tolerated under #319) |
| `OGS-00002` | 70 blank required Analysis values (tolerated under #134) |

## LD resources

Generated from the LD Store Registry's records in `stores/ld/` (docs/spec/ld-store-registry.md). Every column is in `ld-resources.tsv`. Do not edit by hand; regenerate with `pixi run index`.

| LD ID | Label | Kind | Status | Ancestry | n | k | Format | Variants | Bytes | Licence |
|:---|:---|:---|:---|:---|---:|---:|:---|---:|---:|:---|
| `OGL-00001` | hgdp1kgp-v2-EUR-k10 | ld_store | served | EUR | 665 | 10 | 0.1.0 | 8,586,889 | 79,278,843,340 | to confirm |
| `OGL-00002` | hgdp1kgp-v2-AFR-k10 | ld_store | retired | AFR | 608 | 10 | 0.1.0 | 14,374,341 | 241,320,984,050 | to confirm |
| `OGL-00003` | hgdp1kgp-v2-AMR-k10 | ld_store | retired | AMR | 341 | 10 | 0.1.0 | 7,561,067 | 64,344,553,227 | to confirm |
| `OGL-00004` | hgdp1kgp-v2-EAS-k10 | ld_store | retired | EAS | 724 | 10 | 0.1.0 | 7,837,854 | 63,862,446,668 | to confirm |
| `OGL-00005` | hgdp1kgp-v2-SAS-k10 | ld_store | retired | SAS | 672 | 10 | 0.1.0 | 8,879,035 | 84,902,373,722 | to confirm |
| `OGL-00006` | hgdp1kgp-v2-EUR-k10 (Partner Rows) | ld_store | reference | EUR | 665 | 10 | 0.2.0 | 8,586,889 | 478,327,170 | to confirm |
| `OGL-00007` | hgdp1kgp-v2-EUR-k10 | genotype_store | built | EUR | 665 | 10 | 0.1.0 | 8,586,889 | 1,474,533,909 | to confirm |
| `OGL-00008` | hgdp1kgp-v2-AFR-k10 | genotype_store | built | AFR | 608 | 10 | 0.1.0 | 14,374,341 | 2,457,647,129 | to confirm |
| `OGL-00009` | hgdp1kgp-v2-AMR-k10 | genotype_store | built | AMR | 341 | 10 | 0.1.0 | 7,561,067 | 1,297,724,976 | to confirm |
| `OGL-00010` | hgdp1kgp-v2-EAS-k10 | genotype_store | built | EAS | 724 | 10 | 0.1.0 | 7,837,854 | 1,346,250,670 | to confirm |
| `OGL-00011` | hgdp1kgp-v2-SAS-k10 | genotype_store | built | SAS | 672 | 10 | 0.1.0 | 8,879,035 | 1,521,230,360 | to confirm |
| `OGL-00012` | panukb-EUR-k15 | ld_store | built | EUR | 420,542 | 15 | 0.2.0 | 23,128,732 | 675,025,258,262 | CC BY 4.0 |
| `OGL-00013` | ukb-hg38-eur-ld | ld_panel | available | EUR | 49,766 | - | - | - | - | restricted: UK Biobank |
| `OGL-00014` | hgdp1kgp-hg38-ld (AFR) | ld_panel | available | AFR | 804 | - | - | 14,136,388 | 61,615,133,621 | to confirm |
| `OGL-00015` | hgdp1kgp-hg38-ld (EAS) | ld_panel | available | EAS | 817 | - | - | 8,728,585 | 37,595,218,297 | to confirm |
| `OGL-00016` | hgdp1kgp-hg38-ld (SAS) | ld_panel | available | SAS | 783 | - | - | 9,618,254 | 38,938,295,375 | to confirm |
| `OGL-00017` | hgdp1kgp-hg38-amr-ld | ld_panel | available | AMR | 345 | - | - | 12,669,255 | 21,012,529,996 | to confirm |
| `OGL-00018` | hgdp1kgp-hg38-eur-calibration | ld_panel | available | EUR | 771 | - | - | 9,783,946 | 37,123,596,583 | to confirm |
| `OGL-00019` | hgdp1kgp-v2-EUR-k10 (one Store, 0.3.0) | genotype_store | built | EUR | 665 | 10 | 0.3.0 | 8,897,322 | 1,532,406,467 | to confirm |
| `OGL-00020` | hgdp1kgp-v2-AFR-k10 (one Store, 0.3.0) | genotype_store | built | AFR | 608 | 10 | 0.3.0 | 15,003,992 | 2,574,153,384 | to confirm |
| `OGL-00021` | hgdp1kgp-v2-AMR-k10 (one Store, 0.3.0) | genotype_store | built | AMR | 341 | 10 | 0.3.0 | 7,826,850 | 1,347,522,346 | to confirm |
| `OGL-00022` | hgdp1kgp-v2-EAS-k10 (one Store, 0.3.0) | genotype_store | built | EAS | 724 | 10 | 0.3.0 | 8,119,585 | 1,399,096,503 | to confirm |
| `OGL-00023` | hgdp1kgp-v2-SAS-k10 (one Store, 0.3.0) | genotype_store | built | SAS | 672 | 10 | 0.3.0 | 9,200,944 | 1,581,811,874 | to confirm |
| `OGL-00024` | panukb-EUR-X-k15-cpra | ld_store | built | EUR | 420,542 | 15 | 0.3.0 | 23,910,306 | 642,585,639,441 | CC BY 4.0 |
| `OGL-00025` | panukb-hgdp1kgp-cpra-eur-ld-f22266a1 | ld_panel | built | EUR | - | - | - | 20,842,455 | 904,675,679,897 | to confirm |
| `OGL-00026` | hgdp1kgp-v2-cpra-afr-ld-00c20e1c | ld_panel | built | AFR | 608 | - | - | 10,283,793 | 35,489,851,131 | to confirm |
| `OGL-00027` | hgdp1kgp-v2-cpra-amr-ld-d31c36b5 | ld_panel | built | AMR | 341 | - | - | 5,987,412 | 10,722,143,782 | to confirm |
| `OGL-00028` | hgdp1kgp-v2-cpra-eas-ld-9b18a84e | ld_panel | built | EAS | 724 | - | - | 6,577,663 | 22,115,020,083 | to confirm |
| `OGL-00029` | hgdp1kgp-v2-cpra-sas-ld-4a26006f | ld_panel | built | SAS | 672 | - | - | 7,229,197 | 22,686,509,842 | to confirm |
