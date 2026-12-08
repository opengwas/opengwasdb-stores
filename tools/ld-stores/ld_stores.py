#!/usr/bin/env python3
"""Build, import, rebuild and accept the LD Stores and Genotype Stores (#541, #542; docs/spec/ld-store-registry.md).

    pixi run ld-stores build --kind ld_store|genotype_store --panel AMR --out DIR --ld-id OGL-NNNNN
    pixi run ld-stores import --ancestry EUR --metadata M --variants V --chain C (--fasta F | --byte-genome B) \
        --work WORK --out STORE (--ld-id OGL-NNNNN | --plan-only)
    pixi run ld-stores rebuild OGL-00001 --out DIR [--plan-only]
    pixi run ld-stores compare ORIGINAL REBUILT [--keep KEEP]
    pixi run ld-stores compare-plan PLAN REFERENCE

`build` stages a Genotype Store's inputs, runs `opengwasdb ld build` and
`opengwasdb ld validate`, and writes `stores/ld/<ld_id>/record.yaml` with the
build's `rebuild`. A person then writes the record's label, status, licence and
use. Its inputs are the plink2 conversion's (opengwasdb's
`scripts/ld/build_hgdp1kgp.py convert`), from `$OPENGWASDB_LD_PGEN_V2`,
`$OPENGWASDB_LD_KEEP` and `$OPENGWASDB_LD_PCS`, or the flags.

A Genotype Store is **one per ancestry** (opengwasdb ADR 0113): chromosomes 1 to 22, X with its PARs, Y and
MT on one sample axis over the unrelated keep, each read from its own sample mask. The recipe stages
Y and MT with their conversion record and Effective Keep beside them (the mask of the samples the
conversion kept) and X with its drop record, and X's psam must carry every kept sample's sex. The
Store is built in `DIR/` as `hgdp1kgp-v2-<PANEL>-k10.store`. `--store main|Y|MT`, which built three
Stores per panel, is refused. `--chromosomes 22,Y,MT` builds a smaller Store of those
chromosomes alone, as a proof; the default is all 25. It needs a scratch `--ld-root`, and is refused for an LD Store.
`--plan-only` prints the planned engine commands and staged copies and touches nothing; `--preflight` runs
every input check of a build (the pinned checksums included) and stages and builds nothing. An LD Store holds the autosomes alone.

`rebuild` rebuilds a recorded Store into a new directory by running its
record's `rebuild` commands, which validate it once (a `validate` is added when
the record has none). Then it runs the acceptance, without validating again:
`opengwasdb ld info` of both compared field by field, and what the rebuilt
Store's provenance must record (n against its keep file). It writes no record.
It exits 1 on any difference outside the build's own fields, or any problem.

`compare` is the acceptance of two Stores already built, without a record: the
comparison, and what the rebuilt one's provenance must record, n against
`--keep` when given.

`import` imports a Pan-UKB LD Store (EUR alone until ogld#104) with
`opengwasdb ld import`, validates it once and writes its record, its `rebuild`
pinning the four inputs as the Store's `source.sha256` read them. A CPRA
import can forward a read-only `--join-onto` Store and its part ledger. With
`--plan-only` it writes only the engine's plan and lifted tables, with no
network access, and no record. `rebuild --plan-only` does the same from a
record's import. `compare-plan` compares two such plans (`WORK/plan.json`)
chromosome by chromosome, and exits 1 on any difference but the output path.
`--plan-only` needs an engine that has it (probed by the CLI's own "No such
option" error); to run against another engine than the lock's, put its
`opengwasdb` first on PATH.

Each refuses an output that exists. Every engine command is printed with its
time, and runs in build92.sh's environment (one BLAS thread, a `TMPDIR` beside
the Store); run the tool under `nohup` or a terminal multiplexer.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ld_registry import REPO_ROOT, byte_genome, compare, importing, rebuild, recipe, record


def report(found: list[compare.Difference], problems: list[str]) -> int:
    for problem in problems:
        print(f"FAIL {problem}", file=sys.stderr)
    print(compare.render(found) or "no difference")
    failed = compare.failures(found)
    for difference in failed:
        print(f"FAIL {difference.field}: {difference.original!r} -> {difference.rebuilt!r}", file=sys.stderr)
    own = sum(1 for difference in found if difference.build_own)
    tolerated = sum(1 for difference in found if difference.within_tolerance)
    relocated = sum(1 for difference in found if difference.relocated)
    paths = f"{relocated} replayed input path(s), " if relocated else ""
    print(
        f"{len(failed)} failing difference(s), {own} of the build's own, {tolerated} within tolerance, "
        f"{paths}{len(problems)} other problem(s)"
    )
    return 1 if failed or problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ld-stores", description=__doc__.split("\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)
    host = recipe.host_inputs()

    build = commands.add_parser("build", help="build a panel's Store, validate it and write its record")
    build.add_argument("--kind", required=True, choices=record.KINDS)
    build.add_argument("--panel", required=True, choices=recipe.PANELS)
    build.add_argument("--store", help="refused: a Genotype Store is one per ancestry, holding X, Y and MT (ADR 0113)")
    build.add_argument("--plan-only", action="store_true",
                       help="print the planned engine commands and staged copies as JSON, and read, stage and build nothing")
    build.add_argument("--preflight", action="store_true", help="check the inputs and stage and build nothing")
    build.add_argument("--chromosomes", help="a Genotype Store's chromosomes, comma-separated (default: 1 to 22, X, Y, MT); "
                                              "for a small proof build")
    build.add_argument("--out", required=True, type=Path, help="the directory the Store is built in")
    build.add_argument("--ld-id", required=True, help="the record's id, OGL-NNNNN")
    build.add_argument("--threads", type=int, help="default: the kind's, 16 for an LD Store and 8 for a Genotype Store")
    build.add_argument("--pgen-root", type=Path, default=host.pgen_root)
    build.add_argument("--keep-root", type=Path, default=host.keep_root)
    build.add_argument("--pcs-root", type=Path, default=host.pcs_root)
    build.add_argument(byte_genome.FLAG, type=Path, default=host.byte_genome,
                       help=f"the GRCh38 Byte Genome every CPRA is formed on (default: {host.byte_genome})")
    build.add_argument("--ld-stores-root", type=Path,
                       help="the published LD Stores, whose source.sha256 a Genotype Store's autosome copies must match "
                            f"(default: {host.ld_stores_root})")
    build.add_argument("--ld-root", type=Path,
                       help=f"the registry the record is written to (default: {REPO_ROOT / record.LD_ROOT}, the tracked one; "
                            "required with --chromosomes: a proof build writes into a scratch registry)")

    again = commands.add_parser("rebuild", help="rebuild a recorded Store into a new directory, and accept it")
    again.add_argument("ld_id")
    again.add_argument("--out", required=True, type=Path, help="a new directory, outside every recorded Store")
    again.add_argument("--ld-root", type=Path, default=REPO_ROOT / record.LD_ROOT)

    again.add_argument("--plan-only", action="store_true",
                       help="re-plan the record's import alone: its plan and lifted tables, no Store, no network")

    pan = commands.add_parser("import", help="import a Pan-UKB LD Store, validate it and write its record")
    pan.add_argument("--ancestry", required=True,
                     help=f"{', '.join(importing.ANCESTRIES)} alone until {importing.ANCESTRY_ISSUE}")
    for name in importing.BASE_INPUTS:
        pan.add_argument(f"--{name}", required=True, type=Path)
    reference = pan.add_mutually_exclusive_group(required=True)
    reference.add_argument("--fasta", type=Path, help="the GRCh38 FASTA for a legacy import")
    reference.add_argument(byte_genome.FLAG, type=Path, help="the GRCh38 Byte Genome for a CPRA import")
    pan.add_argument("--join-onto", type=Path, help="a compatible read-only autosomal LD Store to join onto")
    pan.add_argument("--ledger", type=Path, help="the import's source part ledger")
    pan.add_argument("--work", required=True, type=Path, help="the import's work directory; the same one resumes it")
    pan.add_argument("--out", required=True, type=Path, help="the Store to write; it must not exist")
    pan.add_argument("--parts", type=Path, help="a read-only directory of parts already downloaded")
    pan.add_argument("--delete-parts", action="store_true", help="delete the import's own downloads once used")
    pan.add_argument("--download-workers", type=int)
    pan.add_argument("--threads", type=int)
    pan.add_argument("--ld-root", type=Path, default=REPO_ROOT / record.LD_ROOT)
    target = pan.add_mutually_exclusive_group(required=True)
    target.add_argument("--ld-id", help="the record's id, OGL-NNNNN")
    target.add_argument("--plan-only", action="store_true", help="write the plan and lifted tables alone, and no record")

    plans = commands.add_parser("compare-plan", help="compare an import's plan.json with a reference plan")
    plans.add_argument("plan", type=Path)
    plans.add_argument("reference", type=Path)

    both = commands.add_parser("compare", help="compare two Stores' `opengwasdb ld info`")
    both.add_argument("original", type=Path)
    both.add_argument("rebuilt", type=Path)
    both.add_argument("--keep", type=Path, help="the keep file the rebuilt Store's n must equal")

    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            if args.store:
                raise recipe.RecipeRefusal(
                    f"--store {args.store}: a Genotype Store is now one per ancestry, holding chromosomes 1 to 22, X, "
                    "Y and MT (opengwasdb ADR 0113); build it without --store")
            inputs = recipe.Inputs(args.pgen_root, args.keep_root, args.pcs_root,
                                   ld_stores_root=args.ld_stores_root or host.ld_stores_root,
                                   byte_genome=args.byte_genome.absolute())
            if args.chromosomes:
                if args.kind != "genotype_store":
                    raise recipe.RecipeRefusal(
                        f"--chromosomes builds a smaller genotype_store as a proof, not an {args.kind}: an LD Store holds "
                        "the autosomes")
                if args.ld_root is None:
                    raise recipe.RecipeRefusal(
                        "--chromosomes is a proof build, which would record a partial Store under the full panel's identity: "
                        "give a scratch --ld-root, never the tracked registry")
                tracked = (REPO_ROOT / record.LD_ROOT).resolve()
                if args.ld_root.resolve().is_relative_to(tracked):
                    raise recipe.RecipeRefusal(
                        f"--ld-root {args.ld_root}: inside the tracked registry {tracked}, where a proof build's partial Store "
                        "would be recorded under the full panel's identity; give a scratch directory")
                inputs = recipe.restrict(inputs, args.chromosomes.split(","))
            plan = recipe.plan_build(args.kind, args.panel, args.out.absolute(), inputs, args.threads)
            ld_root = args.ld_root or REPO_ROOT / record.LD_ROOT
            if args.plan_only:
                print(json.dumps({"chromosomes": list(plan.chromosomes), "commands": [list(c) for c in plan.commands],
                                  "copies": [[str(a), str(b)] for a, b in plan.copies]}, indent=1))
                return 0
            if args.preflight:
                checked = recipe.preflight(plan, ld_root, args.ld_id)
                print(f"preflight ok: {len(checked)} inputs checked; nothing staged or built")
                return 0
            written = recipe.build_store(plan, ld_root, args.ld_id)
            print(f"wrote {written.path}")
            for error in record.load_record(written.path)[1]:
                print(f"  a person writes: {error}")
            return 0
        if args.command == "rebuild":
            plan = rebuild.rebuild_store(args.ld_root, args.ld_id, args.out, plan_only=args.plan_only)
            if args.plan_only:
                print(f"planned {importing.plan_path(plan.work)}; compare it with `ld-stores compare-plan`")
                return 0
            return report(*compare.accept(plan.original, plan.store, recorded_sha256=plan.recorded_sha256,
                                          keep=plan.keep, chain_relocation=plan.chain_relocation))
        if args.command == "import":
            plan = importing.plan_import(
                args.ancestry, out=args.out.absolute(), work=args.work.absolute(),
                **{name: getattr(args, name).absolute() for name in importing.BASE_INPUTS},
                fasta=args.fasta.absolute() if args.fasta is not None else None,
                byte_genome=args.byte_genome.absolute() if args.byte_genome is not None else None,
                join_onto=args.join_onto.absolute() if args.join_onto is not None else None,
                ledger=args.ledger.absolute() if args.ledger is not None else None,
                parts=args.parts.absolute() if args.parts else None, delete_parts=args.delete_parts,
                download_workers=args.download_workers, threads=args.threads, plan_only=args.plan_only,
            )
            if plan.plan_only:
                importing.plan_store(plan)
                print(f"planned {plan.plan_path}")
                return 0
            written = importing.import_store(plan, args.ld_root, args.ld_id)
            print(f"wrote {written.path}")
            for error in record.load_record(written.path)[1]:
                print(f"  a person writes: {error}")
            return 0
        if args.command == "compare-plan":
            replanned, reference = (json.loads(path.read_text(encoding="utf-8")) for path in (args.plan, args.reference))
            found = compare.plan_differences(replanned, reference)
            print(compare.render_plan(found) or "no difference")
            failed = compare.plan_failures(found)
            for difference in failed:
                print(f"FAIL {difference.field}: {difference.original!r} -> {difference.rebuilt!r} "
                      "(reference -> plan)", file=sys.stderr)
            print(f"{len(failed)} failing difference(s), {len(found) - len(failed)} of the run's own")
            return 1 if failed else 0
        return report(*compare.accept(args.original, args.rebuilt, keep=args.keep))
    except (recipe.RecipeRefusal, rebuild.RebuildRefusal) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
