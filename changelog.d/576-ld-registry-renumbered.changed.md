- **The LD Store Registry now lists only the CPRA references, renumbered from OGL-00001. All of them are served
  and public, and Pan-UKB EUR is EUR's default (stores#576; absorbs #552 and #556; ADR 0042 amended).**
  - The twelve rows of `ld-resources.tsv`:
    - OGL-00001 to OGL-00005, the CPRA Genotype Stores (EUR, AFR, AMR, EAS, SAS), `served`;
    - OGL-00006, the Pan-UKB EUR + X CPRA LD Store, `served` and `default` for EUR;
    - OGL-00007 to OGL-00011, the CPRA-native completion panels (EUR composite, AFR, EAS, SAS, AMR);
    - OGL-00012, the HGDP+1kGP EUR calibration panel (formerly OGL-00018).
  - The sorted-form records, formerly OGL-00001 to OGL-00012, are deleted. Nothing had been released, and no one used
    the Data API's LD routes (owner, 7 Dec 2026). Their files stay in reserve until the 0.4.0 cutover (#600).
  - The sorted-form completion panels (formerly OGL-00013 to OGL-00017) keep their declarations, because the 0.3.0
    Build Recipes name them. Each now says `unlisted`, with the reason, in place of `ld_ids`. A declaration with both,
    or with neither, is refused.
  - Every row has `access_posture` (`public`, `controlled` or `embargoed`, the Store Releases' vocabulary): a new last
    column of `ld-resources.tsv` and of the Analysis Catalog's `ld_resources` table. It is required of a record and
    of a listed panel, and never defaulted.
  - The yardstick workload is `yardstick-7`: it drops the LD section, because its two Stores (the former OGL-00006
    and OGL-00007) left the registry and its inputs are ALID-keyed. The GWAS section is unchanged.
  - The Data API serves the new rows once a catalog version is published and the API restarts. That is not part of
    this change.
