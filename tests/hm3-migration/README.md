# HM3 Indexed Variant Subset migration (#211)

Executable proof for stores#211 (epic #214), the registry-side migration that
makes the `hm3` Indexed Variant Subset the default Dense-component artifact
across the existing registry. The audit is the `ogstores.audit_indexed_subsets`
module (`pixi run audit-indexed-subsets`); this suite tests it and the
migrated bundles.

## What was migrated

Every registered Release Bundle with a Dense Component — a `dense` or `hybrid`
`layout` — declares exactly one top-level `indexed_subsets` entry:

```yaml
indexed_subsets:
  - name: hm3
    resource_id: hapmap3-hg38
    variant_list: /data/opengwasdb/reference/hapmap3-hg38/hm3.grch38.alid.txt
    reference_assembly: GRCh38
    checksum: 4a7c82aa625a006ff437dcaa2769b00e056413d54c72e98f7378327c69513398
```

The thirteen in-scope bundles were `OGS-00003`, `OGS-00004`, `OGS-00005`,
`OGS-00008`, `OGS-00009`, `OGS-00010`, `OGS-00011`, `OGS-00012`, `OGS-00013`,
`OGS-00014`, `OGS-00015`, `OGS-00016` and `OGS-00017`. #312 retired `OGS-00010`
and made `OGS-00009` one single-id release that completes its own Store, so its
recipe also declares a `complete` block (ADR 0037). The four Ragged-only
bundles (`OGS-00001`, `OGS-00002`, `OGS-00006`, `OGS-00007`) are byte-for-byte
untouched: a Ragged Store has no Dense Component to index.

The subset is an optional derived artifact (opengwas/opengwasdb ADR 0061). Adding
it changes no Analysis, Analytical Metadata or Store validity, so it mints no
new Store Release: `release.yaml` status, lineage and `analyses.tsv` are
unchanged, and no primary data is rebuilt. The only bundle change is the added
`indexed_subsets` key; every builder option and `post` value is unchanged.

The maintained list is rebuilt against a Store axis, so `hapmap3-hg38` is
derived from the OGS-00009 GRCh38 axis and the same ALID list is applied to
every migrated Dense component; a Store axis that lacks some ALIDs is the
ordinary "absent from the axis" case the builder counts and records.

## The audit

`ogstores.audit_indexed_subsets` prints the full in-scope list and
fails (non-zero) when:

- a Dense-component bundle has no `indexed_subsets` key and no explicit opt-out;
- a Dense-component bundle declares subsets but not `hm3` and has no opt-out;
- a Ragged-only bundle declares any subset;
- a recipe that builds format 0.4.0 (its `build.options` declare `byte-genome`
  and `dbsnp`) declares an entry that does not statically match the maintained
  `hapmap3-hg38` CPRA resource (`resource_id`, `kind`, `location`/`variant_list`,
  `genome_build`/`reference_assembly`, `checksums.cpra_sha256`/`checksum`).

A pre-0.4.0 recipe (the 0.2.2/0.3.0 pilots OGS-00003, -00004, -00005, -00008)
keeps the 0.3.0 ALID list its Store was built against. Its entry is reported as
`declared-pre-0.4.0` (`HM3-ALID` in the listing) and is not compared with the
CPRA resource (stores #607).

It reads only `build.yaml` and the small `resource.yaml`; it never opens the
18.9 MB variant list, a Store, or an association body, so it is CI-safe where
the reference root is absent. The exhaustive byte/row-count check remains the
runtime preflight (`ogstores.resources`) and the resource's own verifier,
`tools/reference-resources/hapmap3-hg38/verify_hm3_resource.py`.

An intentional opt-out is a present, empty `indexed_subsets: []` — a reviewable
statement in the bundle that distinguishes "declared none" from "not migrated".
An absent key on a Dense-component bundle is a loud miss. stores#210 owns the
generator-facing default/opt-out; if it adopts a different marker, this audit
must adopt that marker too.

```sh
pixi run audit-indexed-subsets
pixi run python tests/hm3-migration/test_hm3_migration.py
```

## Scope

Every registered Release Bundle under `stores/` is audited: since #252 that is
the only home for Release Bundles. The audit prints its scope, so an empty
failure list cannot be mistaken for coverage of bundles nobody registered.
