# Ancestry Estimates

`estimates.tsv` holds the shares of ancestry estimated for the Analyses of the five MVP Stores (OGS-00012 to OGS-00016),
which the Analysis Catalog shows (`analysis_catalog.ancestry_estimates`). Their bundles have no Ancestry sidecar. Every
other Store's shares are read from its own `sidecars/ancestry.tsv`, so they don't belong here.

The shares are the mixture of reference super-populations that ancestry assignment fitted each Analysis's allele
frequencies as. They are not shares of participants: people of mixed ancestry and a study of two populations can give
the same shares. A small share can be error in the fit.

`tools/collect_ancestry_estimates.py` copied them from the resolution records that made the bundles, which each
`release.yaml` names with a checksum. Nothing was estimated again. If a
correction changes a Store's allele frequencies, write its rows again: the build notices only a changed Assigned Ancestry. `gate_reason` is that assignment's: `margin` and
`proportion` mean that no group was dominant enough to assign (203 Analyses of OGS-00014), not that the fit is poor.
OGS-00016 is a multi-ancestry release whose bundle leaves every Assigned Ancestry empty, though its records give one.
