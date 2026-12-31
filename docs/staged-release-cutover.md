# Side-by-side Store Release cutover and rollback

Use this runbook for the format-0.4.0 rollout in Stores #566. The staged
checkout and Artifact Root are separate from the serving deployment. The
Store IDs and their relative paths are the same on both sides.
[Stores #566](https://github.com/opengwas/opengwasdb-stores/issues/566)

## Record the two deployments

Record the absolute paths and immutable deployment revisions in the release
handoff before the rehearsal.

| Record | Serving and rollback | Staged and cutover |
|---|---|---|
| Release Bundles | `<serving-checkout>/stores` and its Git revision | `<staged-checkout>/stores` and the reviewed Git revision |
| `OGDB_STORE_ROOT` | Serving Artifact Root holding the 0.3.0 Stores | Staged Artifact Root holding the 0.4.0 Stores |
| `OGDB_CATALOG_ROOT` | `<serving-root>/catalog` | `<staged-root>/catalog` |
| Catalog version | Save `readlink <serving-root>/catalog/current` and the resolved absolute version path | Record the version printed by `pixi run catalog --stage` and its absolute version path |
| Data API and workers | Exact compatible API and worker deployment revisions and their effective settings | Exact candidate API and worker revisions, released ogquery pin, and effective settings |

The Data API loads `OGDB_CATALOG_ROOT` and `OGDB_STORE_ROOT` separately.
`catalog.resolve_version` requires `current` to resolve inside the Catalog
Root's own `versions/`. Catalog reload uses the Store Root already in the
process settings. Each deployment needs both matching roots at startup, and
each root keeps a local `catalog/current -> versions/<version>`.
[Data API source at `add0ae2371c3`](https://github.com/opengwas/ogdb-api/tree/add0ae2371c3aefeb6c0ac298934e2356b85c967/ogdb_api)

## Prepare and rehearse

Use the pinned build runtime from the staged checkout and the approved release
inputs. Use independent writable trees with no shared writable mounts or
hard-linked files. The release coordinator obtains the owner's approval for
each production rehearsal and build, recording the exact command, host, budget
and publication effect. Use fixture paths when rehearsing this runbook locally.

From the staged checkout, set `serving_root`, `serving_checkout`,
`staged_root`, `staged_checkout` and `store_id` from the handoff. Export the
serving paths for each stage command.

```sh
export OPENGWASDB_SERVING_ARTIFACT_ROOT="$serving_root"
export OPENGWASDB_SERVING_REGISTRY_ROOT="$serving_checkout/stores"
pixi run release-dry "$store_id" --stage --config \
  "artifact_root=$staged_root" "registry_root=$staged_checkout/stores"
```

After the dry run and approval, use the same arguments with `pixi run release`.
Check the staged Store and `records/register.json` under
`<staged-root>/<store-id>/` and review the staged bundle's Validation Record.
Commit reviewed Release Bundle records in the staged checkout, including the
`validated` Release Status for any Store to be listed. Build the Catalog from
that clean registry with the same exported serving paths and working directory.

```sh
pixi run catalog --stage --artifact-root "$staged_root" --registry "$staged_checkout/stores"
```

Use the same arguments and serving paths on retry. Confirm the catalog lists
the intended Store IDs and formats and that its `current` resolves to the
reported local version. Recheck the serving path and rollback version from the
handoff. Run the candidate API and workers on the staged pair and record
readiness, the served Catalog version, worker results, and the critical
queries and client checks in #566. Rehearse the rollback below on fixtures
before requesting cutover approval.

## Cut over and roll back

1. Record owner approval for the exact Catalog version, both roots, the API
   and worker revisions, and the commands and host that will activate them.
   Pause Catalog publishers on both roots for the rollback window so the
   verified versions stay pinned. Preserve the previous deployment and its
   compatible Stores.
2. Prepare the candidate deployment with both staged settings and the recorded
   API and worker revisions. Drain or isolate work on the old deployment as
   needed so a candidate API job reaches a compatible worker. Verify readiness,
   the expected Catalog version and a query through a candidate worker. As one
   approved change, activate the matching deployment pair for serving traffic
   and verify those checks again through the serving endpoint.
3. If activation or the serving checks fail, restore routing and the previous
   compatible API and worker deployment with both previous root settings.
   Check that its local `current` still resolves to the saved rollback version
   before returning traffic. Verify readiness, that version and a query through
   a restored worker. Record the result in #566. Keep both roots available
   until the owner decides the rollback window is closed.

## The #566 cutover: a root switch (#602)

The owner ruled on 7 Dec 2026 that nobody used the 0.3.0 Store Releases or the
Data API on this host, so the cutover was a switch of the repository's Artifact
Root rather than an API and worker deployment change.
[Stores #602](https://github.com/opengwas/opengwasdb-stores/issues/602)

| Record | Rollback | The repository's Artifact Root from #602 |
|---|---|---|
| Artifact Root | `/data/opengwasdb/stores`, unchanged: the 0.3.0 archive | `/data/opengwasdb/stores-0.4.0`, named by the tracked `ogstores.yaml`; its catalogue is built after OGS-00011 (#589) |
| Store Releases | the 0.3.0 priority Stores and the 7 outside the priority set | 20 published Stores now, 21 with OGS-00011: the format-0.4.0 Observed-Only priority Stores, and reflink copies of the 7 others (OGS-00002 is superseded and holds no Store) and `by-label/` |

The staged Stores' records already name the new root, so no Release Record was
rewritten and no Store moved. Rolling back means pointing `artifact_root` (and
`OGDB_STORE_ROOT`, `OGDB_CATALOG_ROOT`) at the old root again, with its own
`catalog/current`. Keep the old root until the owner retires it.
