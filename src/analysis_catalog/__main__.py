"""`pixi run catalog`: rebuild the Analysis Catalog from Release Bundles and built Analysis tables.

    pixi run catalog [--registry stores] [--artifact-root PATH] [--stage]

The Artifact Root resolves as everywhere else (`ogstores.paths.artifact_root`):
`--artifact-root`, then `OPENGWASDB_ARTIFACT_ROOT`, then `ogstores.yaml`. Run it
after a merge to `main`, from a dedicated clean checkout of `origin/main`
(`docs/spec/analysis-catalog.md`). An output-only `--artifact-root` override
does not redirect the built Store reads. A rebuild with unchanged inputs writes
nothing. With `--stage`, the registry and Artifact Root must be explicit and
isolated from the serving paths (see the specification).
"""

from __future__ import annotations

import argparse
import contextlib
import sqlite3
import sys
from collections import Counter
from pathlib import Path

from ogstores import paths

from analysis_catalog.build import CatalogError, build_catalog
from analysis_catalog.database import DATABASE


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="analysis_catalog", description=__doc__.split("\n")[0])
    parser.add_argument("--registry", type=Path,
                        help="directory of Release Bundles (default: stores/ of this checkout)")
    parser.add_argument("--artifact-root", type=Path, default=None,
                        help="Artifact Root to publish under (default: resolved as ogstores does)")
    parser.add_argument("--stage", action="store_true",
                        help="publish under explicit staged paths, separate from the serving deployment")
    args = parser.parse_args(argv)
    try:
        if args.stage:
            if args.artifact_root is None or args.registry is None:
                raise paths.StageIsolationError("--stage requires --artifact-root and --registry")
            root, registry = args.artifact_root, args.registry
        else:
            if paths.serving_paths_configured():
                raise paths.StageIsolationError("serving paths are set; pass --stage with explicit staged paths")
            root = paths.artifact_root(args.artifact_root)
            registry = args.registry if args.registry is not None else paths.REPO_ROOT / "stores"
        # An output override changes only where the Catalog is published. Keep
        # reading the deployment's Stores unless this is an isolated stage,
        # whose Stores live beside its staged Catalog (#616).
        store_root = root if args.stage else paths.artifact_root()
        result = build_catalog(registry, root, staged=args.stage, store_root=store_root)
    except (CatalogError, paths.StageIsolationError) as exc:
        print(f"catalog: refused: {exc}", file=sys.stderr)
        return 1
    tally = Counter(d.decision for d in result.decisions)
    print(f"registered: {len(result.decisions)} ("
          + ", ".join(f"{name} {tally[name]}" for name in ("listed", "placeholder", "excluded", "refused")) + ")")
    for decision in result.decisions:
        print(f"  {decision.store_id}: {decision.decision}: {decision.reason}")
    print(f"version: {result.version}")
    if result.published:
        print(f"published: {result.path}")
    elif result.repointed:
        print(f"no new version; current moved to {result.version}")
    else:
        print("unchanged: no-op, nothing written")
    print(f"current: {result.path.parent.parent / 'current'}")
    with contextlib.closing(sqlite3.connect(f"file:{result.path / DATABASE}?mode=ro", uri=True)) as catalog:
        lacking = [row[0] for row in catalog.execute(
            "SELECT store_id FROM stores s WHERE NOT EXISTS (SELECT 1 FROM analyses "
            "WHERE store_id = s.store_id AND n_observed IS NOT NULL) ORDER BY 1")]
        uncounted = [row[0] for row in catalog.execute(
            "SELECT store_id FROM stores s WHERE association_coverage = 'gwas' AND EXISTS (SELECT 1 FROM analyses WHERE "
            "store_id = s.store_id) AND NOT EXISTS (SELECT 1 FROM coverage c JOIN analyses a USING (id) "
            "WHERE a.store_id = s.store_id) ORDER BY 1")]
    if uncounted:
        print(f"not checked for gaps in coverage: {', '.join(uncounted)}: run `pixi run silhouettes`, then this again")
    if lacking:
        print(f"no silhouettes or observed counts for {', '.join(lacking)}: run `pixi run silhouettes`, then this again")
    return 0


if __name__ == "__main__":
    sys.exit(main())
