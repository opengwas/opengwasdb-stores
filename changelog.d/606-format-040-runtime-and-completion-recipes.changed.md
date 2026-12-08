The runtime requires format 0.4.0, and the engine is opengwasdb 0.36.0 with ogquery 0.13 (#606).
A writer phase must now declare `--byte-genome` and `--dbsnp`, and `post_additions` acts on
0.4.0 Stores. The tests whose fixtures built 0.3.0 Stores without those references were
removed rather than ported (owner, 8 Dec 2026).

The 15 priority Build Recipes declare #601's batch (#572, #576; opengwas/opengwasdb#570):
Reference Completion on the CPRA panel of each Store's ancestry (OGL-00007 to -11), except
OGS-00016 and OGS-00027, which stay Observed-Only; Rho on every Dense and Hybrid Store; and
Clumps against the CPRA references (OGL-00001 to -06), with EUR's Y and MT from the
HGDP+1kGP EUR Genotype Store. A recipe's new `post.unassigned_ancestry` passes
`--unassigned-ancestry` to `opengwasdb clump`, so Analyses with no assigned ancestry are
clumped as EUR.

A release that completes its own Store plans its Rho Matrix, Clumps and Indexed Variant
Subsets in the completion phase only (ADR 0037, clarified). A published Observed-Only Store
whose recipe gains them and a `complete` block now goes straight to completion, where the
release used to refuse to re-run its build phase over the published Store.
