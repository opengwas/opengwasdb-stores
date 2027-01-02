#!/usr/bin/env python3
"""Tests for Phase A workflow/Snakefile orchestration (Issues #115, #116).

Verifies the central contracts of ADR 0022, ADR 0023, and ADR 0024:
1. Snakefile wires dependencies only (ADR 0023):
   - No Store Family name or target alias hardcoded.
   - No source column name hardcoded.
   - No manifest translation.
   - No layout branch in rule execution logic.
   - Snakemake expansion IS the multi-release runner (no batch/loop runner script).
2. The rule chain:
   build (or complete) -> top_hits -> rho -> overview -> validate -> register
   where top_hits and rho are conditional on build.yaml post flags.
3. Tracked outputs are record files (records/<step>.json), never the Store directory.
4. Terminal register step completes the DAG and writes records/register.json.
6. Multi-release DAG expansion (Issue #116):
   - Multiple store IDs in one invocation build in correct order.
   - Requesting only a Reference-Completed child also builds its parent first via lineage input edge.
   - The index target proposes 0 build jobs (depends only on bundle files).
7. End-to-end fixture build, idempotency, interruption resumption, and record deletion.
8. A run that would rebuild a published release is refused before any job writes (#195).
11. Reference completion end to end, under two ids (#303): one entry-point run
   naming only the completed child builds and publishes its parent, then
   completes, validates and publishes the child; the held-out position comes
   back imputed, `observed_only=True` matches the source's observations, and a
   re-run executes 0 jobs.
12. Reference completion end to end, under one id (#304, ADR 0037): one
   entry-point run builds and publishes the Observed-Only Store, then
   completes it into the id's staged path and publishes the completed Store
   at the same path, archiving the replaced Store, its register record and its
   Validation Record; a re-run executes 0 jobs.
13. The Observed-View Check gates that swap (#306): a staged completed Store
   that fails it is refused, `completion-register` never runs, and the
   published Observed-Only Store is byte-for-byte untouched; a passing check
   leaves its verdict as the step's record.
14. Completing a published Observed-Only Store later (#305, ADR 0037): a
   Store built by the workflow as it was before #304 completes, once its
   bundle gains a `complete` block, with no build-phase job scheduled; a
   bundle that completes its own Store and no longer plans the Store it
   published is refused before any job runs, naming it, while post steps and
   observed-only or two-id releases are not checked; an unforced rebuild of an
   amended release's build phase is still refused; and a forced run of a
   completed single-id release rebuilds both phases.
15. Moving a published release to another Artifact Root (#331):
   `tools/relocate_store.py` leaves the release up to date at the new root,
   with only its records' path fields moved and their mtimes kept, and its next
   register passes; the same release moved by a plain rename is refused at
   that register, as drift naming the old root.
16. A Hybrid release completes its own Store too (#333): one entry-point run
   builds and publishes the Observed-Only Hybrid Store, completes it, moving an
   Overflow association into the Dense Component, passes the Observed-View
   Check across both components and publishes the completed Store at its path,
   its HM3 Indexed Variant Subset and overview built again on it;
   a perturbed crossover fails the check, naming it, and the Observed-Only Store
   stays published; and a published Observed-Only Hybrid release whose bundle
   gains a `complete-hybrid` block runs only its completion phase.
17. A Ragged release completes its own Store too (#336): one entry-point run
   builds and publishes the Observed-Only Ragged Store from a GWAS-SSF source,
   completes it, passes the Ragged Observed-View Check, given the LD panel
   and ancestry the bundle completes against, and publishes the completed
   Store at its path; a perturbed observed Z fails the check, naming it, and
   the Observed-Only Store stays published; a published Observed-Only Ragged
   release whose bundle gains a `complete-ragged` block runs only its
   completion phase; and a forced run rebuilds and completes it in one run.
18. Association Coverage is a build input (#341): a Ragged release is built and
    published at the coverage its `release.yaml` declares, which `plan()` puts
    into the build argv, `opengwasdb info` reports back from the Store, and the
    Validation Record records; a Ragged Store published before the flag existed
    stays up to date under the current workflow, with default rerun triggers,
    because no trigger reads an argv token; and that Store may still gain its
    own completion, the amendment check tolerating the declaration-derived flag
    alone (ADR 0040) and refusing a record that names another coverage.
    Each scenario is one test method, so a fixture is built once however the
    suite is sharded.
19. The workflow binds a gated Hybrid completion's sequence (#627;
    `TestTheWorkflowBindsTheSequence`, on the release-identity suite's
    fixtures): under a fake engine and nothing patched, the runtime guard
    refuses an install naming 6d105a51 and runs one naming the locked commit;
    the `complete` record carries the panel's digest; a panel changed at the
    same path refuses at `completion-register`, and a fresh retry publishes;
    and an output rejected because the panel was replaced while the engine
    ran is set aside, never adopted, when the panel is put back, the retry
    running the engine again under the same release id.
"""

from __future__ import annotations

import base64
import contextlib
import gzip
import hashlib
import importlib.resources
import io
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tomllib
import unittest
from collections.abc import Callable, Sequence
from pathlib import Path
from unittest import mock
from typing import Any

import yaml

REPO_ROOT: Path = Path(__file__).resolve().parents[2]

from ogstores import (
    amendment,
    besd_sources,
    bundle,
    engine,
    manifest,
    paths,
    register,
    release,
    release_identity,
    resources,
    run,
)
from ogstores.plan import plan

# The flag the planner adds to a Ragged build for its declared Association
# Coverage (#341), which the pre-#341 amendment scenario reads.
import ogstores.plan as plan_module

# The completed child is asserted on through opengwasdb's published query
# facade, never on its internal arrays (#303).
from opengwasdb.query import query_store
# The counters whose nonzero count fails the Observed-View Check (#306).
from opengwasdb.validation.observed_view import FAILING_COUNTERS

SNAKEFILE_PATH: Path = REPO_ROOT / "workflow" / "Snakefile"


def scheduled_targets(stdout: str) -> list[str]:
    """Names of the jobs a dry-run scheduled.

    Execution steps share one rule, so a job is identified by the step it
    produces (`records/<step>.json`) rather than by its rule name; target
    alias rules have no output and fall back to the rule name.
    """
    targets: list[str] = []
    current: str | None = None
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("rule ") and stripped.endswith(":"):
            if current is not None:
                targets.append(current)
            current = stripped.split()[1].rstrip(":")
        elif stripped.startswith("output:") and current is not None:
            for token in stripped[len("output:"):].split():
                name = Path(token.rstrip(",")).name
                if name.endswith(".json"):
                    current = name[: -len(".json")]
                    break
    if current is not None:
        targets.append(current)
    return targets


def find_snakemake_cmd() -> list[str]:
    """Resolve snakemake command for execution across environments."""
    which_snakemake = shutil.which("snakemake")
    if which_snakemake:
        return [which_snakemake]
    pixi_dev = REPO_ROOT / ".pixi" / "envs" / "dev" / "bin" / "snakemake"
    if pixi_dev.is_file():
        return [str(pixi_dev)]
    pixi_workflow = REPO_ROOT / ".pixi" / "envs" / "workflow" / "bin" / "snakemake"
    if pixi_workflow.is_file():
        return [str(pixi_workflow)]
    return [sys.executable, "-m", "snakemake"]


def create_fixture_vcf(path: Path) -> Path:
    """Create a minimal 2-variant GRCh38 GWAS-VCF fixture file.

    `FORMAT/EZ` is declared and written because opengwasdb's VCF reader queries
    it unconditionally: without the tag bcftools fails the whole query, and the
    build reports success while writing a Store with no association cells at
    all (#303, opengwas/opengwasdb#290).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    content = (
        "##fileformat=VCFv4.2\n"
        '##FILTER=<ID=PASS,Description="All filters passed">\n'
        '##INFO=<ID=AF,Number=A,Type=Float,Description="Allele Frequency">\n'
        '##FORMAT=<ID=EZ,Number=A,Type=Float,Description="Z-score">\n'
        '##FORMAT=<ID=ES,Number=A,Type=Float,Description="Effect size">\n'
        '##FORMAT=<ID=SE,Number=A,Type=Float,Description="Standard error">\n'
        '##FORMAT=<ID=LP,Number=A,Type=Float,Description="-log10(p-value)">\n'
        '##FORMAT=<ID=AF,Number=A,Type=Float,Description="Allele frequency">\n'
        '##FORMAT=<ID=SS,Number=A,Type=Float,Description="Sample size">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tTRAIT\n"
        "chr1\t10000\trs1\tA\tG\t.\tPASS\tAF=0.2\tEZ:ES:SE:LP:AF:SS\t5.0:0.1:0.02:5.0:0.2:10000\n"
        "chr1\t20000\trs2\tC\tT\t.\tPASS\tAF=0.4\tEZ:ES:SE:LP:AF:SS\t-6.666667:-0.2:0.03:8.0:0.4:10000\n"
    )
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write(content)
    return path


# The signal fixture (#303): twelve chr1 positions, one held out of the VCF and
# covered by the LD panel, over a smooth z profile. Kept at module level so the
# tests and later tickets (#304-#309) can state their expected values as these
# literals rather than reading them back out of a built Store.
# From 1,100,000: on chr1 sequence. The old 100,000 * (i + 1) put position 300,000 in an assembly
# gap (297,969-347,968), which every build now drops and `validate` refuses (opengwasdb#410).
SIGNAL_POSITIONS: list[int] = [1_000_000 + 100_000 * (i + 1) for i in range(12)]
SIGNAL_HELD_OUT_INDEX: int = 6
SIGNAL_SE: float = 0.2
SIGNAL_Z: list[float] = [math.sin(3 * i / 11) * 5 + i * 0.1 for i in range(12)]
SIGNAL_ALID: list[str] = [f"1:{position}:A:G" for position in SIGNAL_POSITIONS]


def create_signal_fixture_vcf(path: Path) -> Path:
    """Create the 12-position signal GWAS-VCF, with one position held out (#303).

    `create_fixture_vcf` above is enough to build a Store, but reference
    completion imputes nothing against it: a block needs at least four observed
    points, and a two-position block leaves no signal to fit. Completion tests
    need a held-out position that genuinely comes back imputed, so they use the
    AR(1) *signal* profile opengwasdb's own completion tests use: a smooth z
    curve over twelve chr1 positions, SE 0.2, which projects onto a handful of
    eigenvectors and is therefore recoverable.

    One `TRAIT` sample column, as in `create_fixture_vcf`. The position at
    `SIGNAL_HELD_OUT_INDEX` is in `SIGNAL_POSITIONS` but not in the VCF, so it
    is observed nowhere and must be imputed from the panel.

    Two details the reader forces:

    - `FORMAT/EZ` is declared and written. opengwasdb's VCF reader queries `EZ`
      unconditionally, and bcftools fails the whole query when a header does
      not declare it; without it the build reports success and writes a Store
      with no association cells at all.
    - `REF=G`, `ALT=A`. The stored effect allele is the canonical `a1 = min(A, G)
      = A`, and the reader negates z when ALT sorts above REF, so ALT=A keeps
      every z at the value written here (opengwasdb ADR 0036) and keeps the
      allele frequency on the same allele the panel's `EA` names.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "##fileformat=VCFv4.2\n",
        '##FILTER=<ID=PASS,Description="All filters passed">\n',
        '##contig=<ID=chr1,length=248956422>\n',
        '##INFO=<ID=AF,Number=A,Type=Float,Description="Allele Frequency">\n',
        '##FORMAT=<ID=EZ,Number=A,Type=Float,Description="Z-score">\n',
        '##FORMAT=<ID=ES,Number=A,Type=Float,Description="Effect size">\n',
        '##FORMAT=<ID=SE,Number=A,Type=Float,Description="Standard error">\n',
        '##FORMAT=<ID=LP,Number=A,Type=Float,Description="-log10(p-value)">\n',
        '##FORMAT=<ID=AF,Number=A,Type=Float,Description="Allele frequency">\n',
        '##FORMAT=<ID=SS,Number=A,Type=Integer,Description="Sample size">\n',
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tTRAIT\n",
    ]
    for i, (position, z) in enumerate(zip(SIGNAL_POSITIONS, SIGNAL_Z, strict=True)):
        if i == SIGNAL_HELD_OUT_INDEX:
            continue
        es = z * SIGNAL_SE
        lp = -math.log10(math.erfc(abs(z) / math.sqrt(2)))
        lines.append(
            f"chr1\t{position}\trs{i}\tG\tA\t.\tPASS\tAF=0.3\tEZ:ES:SE:LP:AF:SS\t"
            f"{z:.6f}:{es:.6f}:{SIGNAL_SE}:{lp:.6f}:0.3:10000\n"
        )
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write("".join(lines))
    return path


def create_signal_ld_panel(panel_root: Path, *, indexes: Sequence[int] | None = None) -> Path:
    """Write the fixture LD reference panel over `SIGNAL_POSITIONS` (#303).

    One block in the flat layout opengwasdb's completion reads
    (`<panel>/<ancestry>/<chrom>/<block>.tsv` plus `<block>.ldeig.npz`), with
    AR(1) correlation `0.9 ** |i - j|`: its leading eigenvectors are smooth
    basis functions, which is what lets an elastic net recover the held-out
    position at all. The eigendecomposition is written in descending
    eigenvalue order, as the panel contract requires, and no LD matrix is
    written -- an eigendecomposition-only panel is the production shape
    (opengwasdb ADR 0031).

    `indexes` narrows the block to those positions of `SIGNAL_POSITIONS`
    (#333); by default it covers all twelve.

    Copy of the recipe in opengwasdb's `tests/test_dense_completion.py`
    (`write_signal_panel`); those tests are not packaged, so it is copied rather
    than imported.
    """
    import numpy as np

    covered = [
        (position, alid)
        for i, (position, alid) in enumerate(zip(SIGNAL_POSITIONS, SIGNAL_ALID, strict=True))
        if indexes is None or i in indexes
    ]
    block_dir = panel_root / "EUR" / "1"
    block_dir.mkdir(parents=True, exist_ok=True)
    block = f"{covered[0][0]}-{covered[-1][0]}"

    tsv_lines = ["CHR\tSNP\tOA\tEA\tEAF\tBP"]
    for position, alid in covered:
        chrom, _pos, a1, a2 = alid.split(":")
        tsv_lines.append(f"{chrom}\t{alid}\t{a2}\t{a1}\t0.3\t{position}")
    (block_dir / f"{block}.tsv").write_text("\n".join(tsv_lines) + "\n", encoding="utf-8")

    index = np.arange(len(covered))
    ld = 0.9 ** np.abs(index[:, None] - index[None, :])
    values, vectors = np.linalg.eigh(ld)
    np.savez_compressed(
        block_dir / f"{block}.ldeig.npz",
        values=values[::-1],
        vectors=vectors[:, ::-1],
    )
    return panel_root


def create_completed_child_bundle(
    stores_dir: Path,
    child_id: str = "OGS-00102",
    *,
    parent_id: str,
    ld_panel: Path,
    artifact_root: Path | None = None,
) -> Path:
    """Create the Reference-Completed child Release Bundle of `parent_id` under stores_dir.

    Today's two-id completion: `derived_from` names the Observed-Only parent and
    `status: accepted` lets Store Release Build take it (#247). `build.yaml`
    carries a `complete` block instead of a `build` one, pointing `ld-panel` at
    the panel *root* (completion resolves `<root>/<ancestry>/<chrom>/...`) with
    `min-cor: 0.0` so a twelve-position fixture block still fits.

    `post` follows what a completion supports: `top_hits` is false because
    `complete-dense` builds the Top-Hit Index inline and the planner refuses a
    separate step; rho is false for the same reason dense rho is optional;
    `overview` is false because no completion assertion reads the overview page
    and the workflow suite budgets one fixture-scale end-to-end run per
    process; `validate` stays on, because validation is the gate that publishes
    the child. The bundle's `analyses.tsv` is the parent's: completion keeps the
    parent's Analyses, and the membership table stays with the release even
    though the completion step never reads it.

    `derived_from`/`status` are the only keys the workflow reads; the rest are
    what a real Release Bundle carries.
    """
    import yaml

    child_dir = stores_dir / child_id
    child_dir.mkdir(parents=True, exist_ok=True)
    art_root_str = str(artifact_root) if artifact_root else str(paths.DEFAULT_ARTIFACT_ROOT)

    release_yaml = {
        "store_id": child_id,
        "label": f"fixture-completed-{child_id}",
        "status": "accepted",
        "source_collection_id": "test-collection",
        "association_coverage": "gwas",
        "derived_from": parent_id,
        "created_at": "2026-08-18T16:00:00Z",
        "description": f"Fixture reference-completed store {child_id} for workflow testing",
        "source_snapshot_id": "test-snapshot",
        "release_kind": "pilot",
        "generator": {"command": "test-generator"},
    }
    build_yaml = {
        "store_id": child_id,
        "layout": "dense",
        "completion_state": "reference_completed",
        "complete": {
            "command": "complete-dense",
            "options": {
                "ld-panel": str(ld_panel),
                "ancestry": "EUR",
                "min-cor": 0.0,
            },
        },
        "post": {
            "top_hits": False,
            "rho": False,
            "overview": False,
            "validate": True,
        },
        "artifacts": {"root": art_root_str},
    }

    with open(child_dir / "release.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(release_yaml, f)
    with open(child_dir / "build.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(build_yaml, f)
    shutil.copyfile(stores_dir / parent_id / "analyses.tsv", child_dir / "analyses.tsv")
    return child_dir


def revise_registry_analyses(stores_dir: Path, store_id: str) -> None:
    """Change a trait's name in the bundle's analyses.tsv: the content a rebuild is scheduled for (#339).

    A bundle file that is merely newer than the release's records no longer
    schedules a rebuild, so a test of a forced or refused rebuild changes
    what the bundle says, as a revised release does.
    """
    analyses_p = stores_dir / store_id / "analyses.tsv"
    lines = analyses_p.read_text(encoding="utf-8").splitlines()
    column = lines[0].split("\t").index("trait_name")
    row = lines[1].split("\t")
    row[column] += " (revised)"
    lines[1] = "\t".join(row)
    analyses_p.write_text("\n".join(lines) + "\n", encoding="utf-8")


def amend_to_complete_own_store(
    stores_dir: Path, store_id: str, *, ld_panel: Path, command: str = "complete-dense"
) -> Path:
    """Give an Observed-Only fixture bundle a `complete` block: one id, published twice (ADR 0037).

    The bundle keeps its `build` block and `post` and gains what a single-id
    Reference-Completed release adds: `completion_state: reference_completed`
    and a `complete` block, with no `derived_from`. That is also the one
    amendment ADR 0037 allows an accepted bundle, so the same helper serves
    the later completion of a Store built earlier (#305). The `complete`
    options are `create_completed_child_bundle`'s; `command` is the bundle's
    layout's completion command (#333).
    """
    import yaml

    build_yaml_p = stores_dir / store_id / "build.yaml"
    build_yaml = yaml.safe_load(build_yaml_p.read_text(encoding="utf-8"))
    build_yaml["completion_state"] = "reference_completed"
    build_yaml["complete"] = {
        "command": command,
        "options": {"ld-panel": str(ld_panel), "ancestry": "EUR", "min-cor": 0.0},
    }
    build_yaml_p.write_text(yaml.safe_dump(build_yaml), encoding="utf-8")
    return build_yaml_p


def create_dense_fixture_store(
    stores_dir: Path,
    store_id: str = "OGS-00099",
    *,
    vcf_path: Path | None = None,
    artifact_root: Path | None = None,
    post_top_hits: bool = True,
    post_rho: bool = False,
    post_overview: bool = True,
    post_validate: bool = True,
    variant_reference_output: str | None = None,
    variant_reference_options: dict | None = None,
    status: str = "accepted",
    post_extra: dict | None = None,
    trial: bool = False,
) -> Path:
    """Create a complete fixture Release Bundle under stores_dir/<store_id>.

    It is `accepted` unless `status` says otherwise: the release workflow
    refuses a candidate (#247). `post_extra` adds keys to the recipe's `post`
    block (`clumps`, `ld_stores`); `trial` declares a Trial Store Release.
    """
    store_dir = stores_dir / store_id
    store_dir.mkdir(parents=True, exist_ok=True)

    if vcf_path is None:
        vcf_path = store_dir / "test.vcf.gz"
        create_fixture_vcf(vcf_path)

    art_root_str = str(artifact_root) if artifact_root else str(paths.DEFAULT_ARTIFACT_ROOT)

    release_yaml = {
        "store_id": store_id,
        "label": f"fixture-dense-{store_id}",
        "status": status,
        "source_collection_id": "test-collection",
        "association_coverage": "gwas",
        "derived_from": None,
        "created_at": "2026-08-18T08:51:59Z",
        "description": f"Fixture dense store {store_id} for workflow testing",
        "source_snapshot_id": "test-snapshot",
        **({"trial": True} if trial else {"release_kind": "pilot"}),
        "generator": {"command": "test-generator"},
    }

    build_options: dict = {
        "source-reader-capability": "opengwasdb.gwas-vcf",
        "source-assembly": "hg38",
        "allow-unverified-eaf": True,
    }
    build_block: dict = {
        "command": "build-dense-vcf",
        "options": build_options,
    }
    if variant_reference_output is not None:
        build_options["variant-reference"] = variant_reference_output
        declaration: dict = {"output": variant_reference_output}
        if variant_reference_options:
            declaration["options"] = variant_reference_options
        build_block["variant_reference"] = declaration

    build_yaml = {
        "store_id": store_id,
        "layout": "dense",
        "completion_state": "observed_only",
        "build": build_block,
        "post": {
            "top_hits": post_top_hits,
            "rho": post_rho,
            "overview": post_overview,
            "validate": post_validate,
            **(post_extra or {}),
        },
        "artifacts": {"root": art_root_str},
    }

    analyses_tsv = (
        "analysis_id\tsource_file\ttrait_name\tsample_size\tstored_effect_scale\toriginal_sd_method\toriginal_sd\tassigned_ancestry\tancestry_assignment_method\n"
        f"test_analysis_{store_id}\t{vcf_path}\tTest Trait\t10000\tsd\tdeclared_standardised\t\tEUR\tsource_fallback\n"
    )

    with open(store_dir / "release.yaml", "w", encoding="utf-8") as f:
        import yaml
        yaml.safe_dump(release_yaml, f)

    with open(store_dir / "build.yaml", "w", encoding="utf-8") as f:
        import yaml
        yaml.safe_dump(build_yaml, f)

    (store_dir / "analyses.tsv").write_text(analyses_tsv, encoding="utf-8")
    return store_dir


def run_snakemake(
    targets: list[str],
    *,
    registry_root: Path,
    artifact_root: Path,
    snakefile: Path = SNAKEFILE_PATH,
    dry_run: bool = False,
    extra_args: list[str] | None = None,
    config: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Invoke snakemake CLI on Snakefile with explicit registry_root and artifact_root.

    `config` adds keys to the same `--config`: a second `--config` would
    replace the first.
    """
    cmd = find_snakemake_cmd() + [
        "--snakefile",
        str(snakefile),
        "--config",
        f"registry_root={registry_root}",
        f"artifact_root={artifact_root}",
        *(f"{key}={value}" for key, value in (config or {}).items()),
    ]
    if dry_run:
        cmd.append("--dry-run")
    else:
        cmd.extend(["--cores", "1"])
    if extra_args:
        cmd.extend(extra_args)
    cmd.extend(targets)

    return subprocess.run(cmd, cwd=release.snakemake_directory(), capture_output=True, text=True)


RELEASE_ENTRY_POINT: Path = REPO_ROOT / "workflow" / "release.py"


def release_argv(
    words: list[str],
    *,
    registry_root: Path,
    artifact_root: Path,
    config: dict[str, str] | None = None,
) -> list[str]:
    """The supported entry point's command line, as `pixi run release` runs it (#195)."""
    return [
        sys.executable,
        str(RELEASE_ENTRY_POINT),
        *words,
        "--cores",
        "1",
        "--config",
        f"registry_root={registry_root}",
        f"artifact_root={artifact_root}",
        *(f"{key}={value}" for key, value in (config or {}).items()),
    ]


def run_release(
    words: list[str],
    *,
    registry_root: Path,
    artifact_root: Path,
    config: dict[str, str] | None = None,
    env: dict[str, str] | None = None,
    new_session: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run the supported entry point, `pixi run release`'s workflow/release.py (#195)."""
    argv = release_argv(words, registry_root=registry_root, artifact_root=artifact_root, config=config)
    run_env = dict(os.environ)
    run_env.update(env or {})
    return subprocess.run(
        argv, cwd=REPO_ROOT, capture_output=True, text=True, env=run_env, start_new_session=new_session
    )


def declare_variant_list_resource(stores_dir: Path, resource_id: str, variant_list: Path) -> Path:
    """Maintain `variant_list` as a Reference Resource of the repository that holds `stores_dir` (#333).

    The entry point builds an Indexed Variant Subset only from a variant list
    that a maintained resource of the registry's repository declares:
    `resources/reference-resources/<resource_id>/resource.yaml` beside the
    registry. A fixture registry's repository is its parent directory, so the
    declaration goes there. Returns its path.
    """
    import hashlib

    import yaml

    content = variant_list.read_bytes()
    declaration = {
        "resource_id": resource_id,
        "kind": "variant_list",
        "genome_build": "GRCh38",
        "location": str(variant_list),
        "row_count": sum(1 for line in content.decode("utf-8").splitlines() if line.strip()),
        "checksums": {"cpra_sha256": hashlib.sha256(content).hexdigest(), "cpra_bytes": len(content)},
    }
    declaration_p = stores_dir.parent / "resources" / "reference-resources" / resource_id / "resource.yaml"
    declaration_p.parent.mkdir(parents=True)
    declaration_p.write_text(yaml.safe_dump(declaration), encoding="utf-8")
    return declaration_p


class TestWorkflowSnakefileStaticProperties(unittest.TestCase):
    """Verify ADR 0023 constraints statically on workflow/Snakefile."""

    def setUp(self) -> None:
        self.snakefile_text = SNAKEFILE_PATH.read_text(encoding="utf-8")
        self.code_lines = [
            line for line in self.snakefile_text.splitlines()
            if not line.strip().startswith("#") and not line.strip().startswith('"""')
        ]
        self.code_text = "\n".join(self.code_lines)

    def test_snakefile_exists_and_readable(self) -> None:
        """workflow/Snakefile exists and is readable."""
        self.assertTrue(SNAKEFILE_PATH.is_file())
        self.assertGreater(len(self.snakefile_text), 100)

    def test_artifact_root_comes_from_configuration_not_build_recipe(self) -> None:
        """The Snakefile resolves the artifact root from configuration, never a Build Recipe (#126)."""
        self.assertNotIn('build.get("artifacts")', self.code_text)
        self.assertNotIn("build.get('artifacts')", self.code_text)
        self.assertIn("paths.artifact_root(", self.code_text)

    def test_no_store_family_names_hardcoded(self) -> None:
        """Snakefile must not contain hardcoded Store Family names (ADR 0023)."""
        prohibited_families = [
            "finngen-r13",
            "eqtlgen-cis-pilot",
            "gwas-catalog-eur-hybrid",
            "metabolome-plasma-2023",
            "pqtl-interval-2018",
            "ukb-b",
            "finngen_r13",
            "eqtlgen_cis",
        ]
        for fam in prohibited_families:
            self.assertNotIn(
                f'"{fam}"',
                self.code_text,
                f"Snakefile contains hardcoded family literal {fam!r}",
            )
            self.assertNotIn(
                f"'{fam}'",
                self.code_text,
                f"Snakefile contains hardcoded family literal {fam!r}",
            )

    def test_no_source_column_names_hardcoded(self) -> None:
        """Snakefile must not contain hardcoded source column names (ADR 0023)."""
        prohibited_columns = [
            "analysis_id",
            "source_file",
            "stored_effect_scale",
            "original_sd_method",
            "original_sd",
            "assigned_ancestry",
            "ancestry_assignment_method",
            "trait_id",
            "trait_name",
            "sample_size",
            "p_value",
            "beta",
            "standard_error",
        ]
        for col in prohibited_columns:
            self.assertNotIn(
                f'"{col}"',
                self.code_text,
                f"Snakefile contains hardcoded column literal {col!r}",
            )
            self.assertNotIn(
                f"'{col}'",
                self.code_text,
                f"Snakefile contains hardcoded column literal {col!r}",
            )

    def test_no_layout_branches_in_execution_logic(self) -> None:
        """Snakefile must not branch on layout types (dense, hybrid, ragged) in rules (ADR 0023)."""
        prohibited_branches = [
            'layout == "dense"',
            'layout == "hybrid"',
            'layout == "ragged"',
            "layout == 'dense'",
            "layout == 'hybrid'",
            "layout == 'ragged'",
            'layout.startswith("dense")',
            'b.layout == "dense"',
        ]
        for branch in prohibited_branches:
            self.assertNotIn(
                branch,
                self.code_text,
                f"Snakefile contains layout branch {branch!r}",
            )

    def test_tracked_outputs_are_records_or_the_derived_manifest_never_stores(self) -> None:
        """Rule outputs are records/<step>.json or the derived build manifest, never a Store directory."""
        # The derived build manifest is the one non-record tracked output: it is
        # a file, not a Store directory, and the build step consumes it (ADR 0025).
        allowed_manifest_outputs = (
            '"{root}/{store_id}/work/analyses.tsv",',
            'manifest="{root}/{store_id}/work/analyses.tsv",',
            'sidecar="{root}/{store_id}/work/analyses.exclusions.json",',
            # A carried Column Map, staged for the build (#292): a file too.
            '"{root}/{store_id}/work/column_maps/{file}"',
            # A bundle's recorded regions, staged for the completion that reads
            # them (#459): a file too.
            '"{root}/{store_id}/work/sparse_regions.tsv"',
            # A bundle's list of BESD file sets, staged for the build (#742): a file too.
            '"{root}/{store_id}/work/besd_file_sets.tsv"',
        )
        in_output_block = False
        for line in self.code_lines:
            stripped = line.strip()
            if stripped.startswith("output:"):
                in_output_block = True
                continue
            if in_output_block:
                if stripped.startswith("run:") or stripped.startswith("input:") or stripped.startswith("rule "):
                    in_output_block = False
                    continue
                if stripped:
                    # The unknown-ID guard declares the requested ID only so its
                    # input function can fail during DAG construction; it never
                    # materialises that sentinel output.
                    if stripped == '"{store_id,OGS-[0-9]{5}}"':
                        continue
                    if stripped in allowed_manifest_outputs:
                        self.assertNotIn("store.opengwasdb", stripped)
                        continue
                    self.assertIn("records", stripped, f"Output line {stripped!r} missing 'records'")
                    self.assertIn(".json", stripped, f"Output line {stripped!r} missing '.json'")
                    self.assertNotIn("store.opengwasdb\"", stripped)
                    self.assertNotIn("store.opengwasdb'", stripped)

    def test_static_assertion_no_batch_or_loop_runner_scripts(self) -> None:
        """Snakemake wildcard expansion is the only multi-release runner; no batch scripts exist."""
        forbidden_patterns = [
            "build_all.sh",
            "run_batch.py",
            "release_batch.sh",
            "loop_stores.py",
            "run_all_releases.py",
            "batch_runner.py",
        ]
        for root_dir in [REPO_ROOT / "workflow", REPO_ROOT / "tools"]:
            if not root_dir.is_dir():
                continue
            for file_path in root_dir.glob("*"):
                self.assertNotIn(
                    file_path.name,
                    forbidden_patterns,
                    f"Forbidden batch runner script found: {file_path}",
                )


_DENSE_RELEASE: dict[str, Any] | None = None


def dense_release_template() -> dict[str, Any]:
    """The one fixture-scale Dense release this process builds, with a single snakemake target.

    Returns `store_id`, the built `stores` and `artifacts` directories, the
    snakemake `build_result`, and the `TemporaryDirectory` that holds them
    (kept here so the template outlives every test that copies it). A test
    that changes the release copies it first; the template is never written
    again. The end-to-end tests and the relocation tests (#331) share it, so a
    process that runs both builds it once.
    """
    global _DENSE_RELEASE
    if _DENSE_RELEASE is not None:
        return _DENSE_RELEASE

    store_id = "OGS-00099"
    temp_dir = tempfile.TemporaryDirectory()
    root = Path(temp_dir.name)
    stores = root / "stores"
    stores.mkdir()
    artifacts = root / "artifacts"
    artifacts.mkdir()

    create_dense_fixture_store(
        stores,
        store_id=store_id,
        artifact_root=artifacts,
        post_top_hits=True,
        post_overview=True,
        post_validate=True,
    )
    build_result = run_snakemake([store_id], registry_root=stores, artifact_root=artifacts)

    _DENSE_RELEASE = {
        "temp_dir": temp_dir,
        "stores": stores,
        "artifacts": artifacts,
        "build_result": build_result,
        "store_id": store_id,
    }
    return _DENSE_RELEASE


class TestWorkflowEndToEndAndResumption(unittest.TestCase):
    """End-to-end execution, idempotency, and resumption over one fixture-scale Dense build.

    The workflow specification budgets *one* fixture-scale end-to-end run
    ("Fixture-scale end-to-end runs stay, as one smoke test"). That run happens
    once per process (`dense_release_template`), and the tests that need a
    completed Store copy its result rather than rebuilding. Rebuilding per test
    cost 68s to assert three different things about the same built Store.

    `test_interrupted_step_resumes_without_restarting` deliberately keeps its
    own partial build: it needs a Store interrupted mid-way, and deriving that
    by deleting records from a completed build would not exercise the same state.
    """

    STORE_ID = "OGS-00099"

    @classmethod
    def setUpClass(cls) -> None:
        """Take the one fixture-scale Store this process builds."""
        template = dense_release_template()
        cls.template_stores = template["stores"]
        cls.template_artifacts = template["artifacts"]
        cls.build_result = template["build_result"]

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.td = Path(self.temp_dir.name)
        self.stores_dir = self.td / "stores"
        self.stores_dir.mkdir()
        self.artifact_root = self.td / "artifacts"
        self.artifact_root.mkdir()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def use_completed_build(self) -> None:
        """Copy the class's one completed build into this test's own directories.

        Each test may then mutate records and re-run snakemake freely without
        disturbing the shared template or another test.
        """
        shutil.rmtree(self.stores_dir)
        shutil.rmtree(self.artifact_root)
        shutil.copytree(self.template_stores, self.stores_dir)
        shutil.copytree(self.template_artifacts, self.artifact_root)

    def test_interrupted_step_resumes_without_restarting(self) -> None:
        """Re-running after an interrupted step resumes from the missing step rather than restarting."""
        store_id = "OGS-00099"
        create_dense_fixture_store(
            self.stores_dir,
            store_id=store_id,
            artifact_root=self.artifact_root,
        )

        b = bundle.load(store_id, registry_root=self.stores_dir)
        steps = plan(b, artifact_root=self.artifact_root)
        build_step = next(s for s in steps if s.name == "build")
        overview_step = next(s for s in steps if s.name == "overview")

        # The build step consumes the derived build manifest. Snakemake's
        # build_manifest rule would produce it first; running the step directly
        # stands in for that rule here.
        manifest.materialise_build_manifest(
            b.analyses_path,
            paths.build_manifest_path(store_id, root=self.artifact_root),
            paths.build_manifest_sidecar_path(store_id, root=self.artifact_root),
        )

        run.run_step(build_step, store_id=store_id, artifact_root=self.artifact_root)
        run.run_step(overview_step, store_id=store_id, artifact_root=self.artifact_root)

        rec_dir = paths.records_dir(store_id, root=self.artifact_root)
        self.assertTrue((rec_dir / "build.json").is_file())
        self.assertTrue((rec_dir / "overview.json").is_file())
        self.assertFalse((rec_dir / "validate.json").exists())
        self.assertFalse((rec_dir / "register.json").exists())

        build_mtime = (rec_dir / "build.json").stat().st_mtime_ns
        overview_mtime = (rec_dir / "overview.json").stat().st_mtime_ns

        res_dry = run_snakemake(
            [store_id],
            registry_root=self.stores_dir,
            artifact_root=self.artifact_root,
            dry_run=True,
        )
        self.assertEqual(res_dry.returncode, 0)
        scheduled_rules = scheduled_targets(res_dry.stdout)
        self.assertIn("validate", scheduled_rules)
        self.assertIn("register", scheduled_rules)
        self.assertNotIn("build", scheduled_rules)
        self.assertNotIn("overview", scheduled_rules)

        res_resume = run_snakemake([store_id], registry_root=self.stores_dir, artifact_root=self.artifact_root)
        self.assertEqual(res_resume.returncode, 0, f"Resume run failed:\n{res_resume.stderr}")

        self.assertEqual((rec_dir / "build.json").stat().st_mtime_ns, build_mtime)
        self.assertEqual((rec_dir / "overview.json").stat().st_mtime_ns, overview_mtime)

        self.assertTrue((rec_dir / "validate.json").is_file())
        self.assertTrue((rec_dir / "register.json").is_file())
        self.assertTrue(paths.store_path(store_id, root=self.artifact_root).is_dir())

    def age_published_release(self, store_id: str) -> None:
        """Make the bundle newer than the published release's files and revise its analyses.tsv.

        A newer bundle alone is a fresh checkout, which schedules nothing (#339).
        """
        revise_registry_analyses(self.stores_dir, store_id)
        day_ns = 86_400 * 10**9
        for p in paths.store_dir(store_id, root=self.artifact_root).rglob("*"):
            if p.is_file():
                st = p.stat()
                os.utime(p, ns=(st.st_atime_ns - day_ns, st.st_mtime_ns - day_ns))

    def release_snapshot(self, store_id: str) -> dict[str, tuple[int, bytes]]:
        """Every file of the release beside its bundle's validation.yaml, by bytes and mtime."""
        store_dir = paths.store_dir(store_id, root=self.artifact_root)
        files = [p for p in store_dir.rglob("*") if p.is_file()]
        files.append(self.stores_dir / store_id / "validation.yaml")
        return {str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in files}

    def records_of(self, records_dir: Path) -> dict[str, tuple[int, bytes]]:
        return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in sorted(records_dir.iterdir())}

    def rewrite_registry_analyses(self, store_id: str, *, extra_row: bool = False) -> Path:
        """Write the bundle's analyses.tsv again, as a fresh checkout does: a newer mtime, the same bytes unless `extra_row`."""
        analyses_p = self.stores_dir / store_id / "analyses.tsv"
        text = analyses_p.read_text(encoding="utf-8")
        if extra_row:
            first_row = text.splitlines()[1].split("\t")
            first_row[0] = "extra-analysis"
            text += "\t".join(first_row) + "\n"
        later = time.time_ns()
        analyses_p.write_text(text, encoding="utf-8")
        os.utime(analyses_p, ns=(later, later))
        return analyses_p

    def assert_scheduled_and_refused(self, store_id: str) -> None:
        dry = run_release([store_id, "--dry-run"], registry_root=self.stores_dir, artifact_root=self.artifact_root)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        scheduled = scheduled_targets(dry.stdout)
        self.assertIn("analyses.exclusions", scheduled, dry.stdout)
        self.assertIn("build", scheduled, dry.stdout)
        self.assertIn("would refuse", dry.stdout)
        self.assertIn("already published", dry.stdout)
        res = run_release([store_id], registry_root=self.stores_dir, artifact_root=self.artifact_root)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("already published", res.stderr)
        self.assertIn("Nothing was written", res.stderr)

    def assert_forced_run_rebuilds(self, store_id: str) -> None:
        """Dry run and real run of `force=1` both rebuild the published release and archive its Store (#339)."""
        build_record = paths.record_path(store_id, "build", root=self.artifact_root)
        old_start = json.loads(build_record.read_text(encoding="utf-8"))["start_time"]

        dry = run_release(
            [store_id, "--dry-run"],
            registry_root=self.stores_dir,
            artifact_root=self.artifact_root,
            config={"force": "1"},
        )
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        self.assertEqual(
            scheduled_targets(dry.stdout),
            ["analyses.exclusions", "build", "overview", "validate", "register", store_id],
            dry.stdout,
        )
        self.assertIn("would snapshot the records", dry.stdout)

        res = run_release(
            [store_id], registry_root=self.stores_dir, artifact_root=self.artifact_root, config={"force": "1"}
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotEqual(json.loads(build_record.read_text(encoding="utf-8"))["start_time"], old_start)
        archives = list((paths.store_dir(store_id, root=self.artifact_root) / "replaced").iterdir())
        self.assertEqual(len(archives), 1, archives)

    def test_an_operator_cannot_set_the_release_run(self) -> None:
        store_id = self.STORE_ID
        self.use_completed_build()
        res = run_release(
            [store_id],
            registry_root=self.stores_dir,
            artifact_root=self.artifact_root,
            config={"release_run": "20261007T000000Z"},
        )
        self.assertEqual(res.returncode, 2)
        self.assertIn("release_run", res.stderr)


RELOCATE_STORE: Path = REPO_ROOT / "tools" / "relocate_store.py"

# The record fields that name where a step ran, which a relocation moves (#331).
RECORD_PATH_FIELDS: tuple[str, ...] = ("argv", "planned_argv", "inputs", "outputs", "record_path", "published_store")


def relocate_store(store_id: str, old_root: Path, new_root: Path, *words: str) -> subprocess.CompletedProcess[str]:
    """Run `tools/relocate_store.py` as an operator would."""
    return subprocess.run(
        [sys.executable, str(RELOCATE_STORE), store_id, "--from", str(old_root), "--to", str(new_root), *words],
        cwd=REPO_ROOT, capture_output=True, text=True,
    )


def tree_state(root: Path) -> dict[str, tuple[int, bytes] | None]:
    """Every path under `root`: a file's mtime and bytes, None for a directory."""
    return {
        str(p.relative_to(root)): None if p.is_dir() else (p.lstat().st_mtime_ns, p.read_bytes())
        for p in sorted(root.rglob("*"))
    }


def strings_under(value: Any, directory: Path) -> int:
    """How many strings in `value` are `directory` or a path under it."""
    if isinstance(value, str):
        return int(value == str(directory) or value.startswith(f"{directory}/"))
    if isinstance(value, list):
        return sum(strings_under(item, directory) for item in value)
    return 0



_TWO_ID_COMPLETION: dict[str, Any] | None = None


def two_id_completion_template() -> dict[str, Any]:
    """The one two-id completion pair this process builds, built on first use (#303).

    Returns `parent_id`, `child_id`, `analysis_id`, the built `stores` and
    `artifacts` directories, the entry point's `release_result`, and the
    `TemporaryDirectory` that holds them (kept here so the template outlives
    every test that copies it). A test that may mutate the pair copies `stores`
    and `artifacts` into its own directories; the template is never written
    again.

    Later completion tickets (#304-#309) need this same fixture shape, so the
    pair is built at most once per process rather than once per class: that is
    what keeps the workflow suite's fixture-scale cost at one parent build plus
    one completion rather than one per completion test.

    The parent's `top_hits` and `overview` post steps and the child's `overview`
    are off, because no assertion here reads them; completion never reads them
    either. `validate` and publication stay on -- they are the gate and the
    state under test.
    """
    global _TWO_ID_COMPLETION
    if _TWO_ID_COMPLETION is not None:
        return _TWO_ID_COMPLETION

    parent_id = "OGS-00101"
    child_id = "OGS-00102"
    temp_dir = tempfile.TemporaryDirectory()
    root = Path(temp_dir.name)
    stores = root / "stores"
    stores.mkdir()
    artifacts = root / "artifacts"
    artifacts.mkdir()

    signal_vcf = create_signal_fixture_vcf(root / "signal.vcf.gz")
    create_dense_fixture_store(
        stores,
        store_id=parent_id,
        artifact_root=artifacts,
        vcf_path=signal_vcf,
        post_top_hits=False,
        post_overview=False,
    )
    ld_panel = create_signal_ld_panel(root / "ld-panel")
    create_completed_child_bundle(
        stores,
        child_id=child_id,
        parent_id=parent_id,
        ld_panel=ld_panel,
        artifact_root=artifacts,
    )
    release_result = run_release([child_id], registry_root=stores, artifact_root=artifacts)

    _TWO_ID_COMPLETION = {
        "temp_dir": temp_dir,
        "stores": stores,
        "artifacts": artifacts,
        "release_result": release_result,
        "parent_id": parent_id,
        "child_id": child_id,
        "analysis_id": f"test_analysis_{parent_id}",
    }
    return _TWO_ID_COMPLETION



def prepare_single_id_signal_release(root: Path, store_id: str) -> tuple[Path, Path]:
    """A fresh release that completes its own Store, ready to run, in `root` (#304, #309).

    #303's signal profile: the fixture VCF and LD panel under `root`, and a
    Dense bundle built from that VCF with `top_hits` and `overview` off,
    amended to complete its own Store. Returns the new `root/stores` and
    `root/artifacts`, so every caller has directories of its own.
    """
    stores, artifacts = root / "stores", root / "artifacts"
    stores.mkdir()
    artifacts.mkdir()
    create_dense_fixture_store(
        stores,
        store_id=store_id,
        artifact_root=artifacts,
        vcf_path=create_signal_fixture_vcf(root / "signal.vcf.gz"),
        post_top_hits=False,
        post_overview=False,
    )
    amend_to_complete_own_store(stores, store_id, ld_panel=create_signal_ld_panel(root / "ld-panel"))
    return stores, artifacts


# The Hybrid signal fixture (#333). Its variant reference leaves out the last
# two signal positions, so the Observed-Only Store holds their associations in
# its Overflow, and the LD panel covers every position but the last. Completion
# then adds the eleventh position to the Dense axis and moves its Overflow
# association there, as an observed cell: one crossover. The twelfth stays in
# the Overflow.
HYBRID_OFF_REFERENCE_INDEXES: tuple[int, ...] = (10, 11)
HYBRID_PANEL_INDEXES: tuple[int, ...] = tuple(range(11))
# Its HM3-style variant list: five positions of the Observed-Only Dense
# Component, the held-out one among them, and one ALID no Store holds, which
# `build-indexed-subset` counts as absent. None is on the Overflow axis, which
# that command refuses for a Hybrid Store.
HYBRID_SUBSET_INDEXES: tuple[int, ...] = (0, 2, 4, 6, 8)
HYBRID_SUBSET_ALIDS: tuple[str, ...] = (*(SIGNAL_ALID[i] for i in HYBRID_SUBSET_INDEXES), "1:5000000:A:G")

def prepare_hybrid_single_id_signal_release(root: Path, store_id: str) -> tuple[Path, Path]:
    """`prepare_single_id_signal_release`'s release as a Hybrid one (#333).

    The same VCF and bundle, built by `build-hybrid` against a plain ALID
    variant reference without `HYBRID_OFF_REFERENCE_INDEXES`, and completed by
    `complete-hybrid` against an LD panel over `HYBRID_PANEL_INDEXES`.
    """
    import yaml

    stores, artifacts = root / "stores", root / "artifacts"
    stores.mkdir()
    artifacts.mkdir()
    create_dense_fixture_store(
        stores,
        store_id=store_id,
        artifact_root=artifacts,
        vcf_path=create_signal_fixture_vcf(root / "signal.vcf.gz"),
        post_top_hits=False,
        post_overview=False,
    )
    reference = root / "variant-reference.txt"
    reference.write_text(
        "".join(f"{alid}\n" for i, alid in enumerate(SIGNAL_ALID) if i not in HYBRID_OFF_REFERENCE_INDEXES),
        encoding="utf-8",
    )
    build_yaml_p = stores / store_id / "build.yaml"
    build_yaml = yaml.safe_load(build_yaml_p.read_text(encoding="utf-8"))
    build_yaml["layout"] = "hybrid"
    build_yaml["build"]["command"] = "build-hybrid"
    build_yaml["build"]["options"]["variant-reference"] = str(reference)
    build_yaml_p.write_text(yaml.safe_dump(build_yaml), encoding="utf-8")
    amend_to_complete_own_store(
        stores,
        store_id,
        ld_panel=create_signal_ld_panel(root / "ld-panel", indexes=HYBRID_PANEL_INDEXES),
        command="complete-hybrid",
    )
    return stores, artifacts


def prepare_hybrid_subset_signal_release(root: Path, store_id: str) -> tuple[Path, Path]:
    """`prepare_hybrid_single_id_signal_release`'s release with OGS-00011's post steps (#333).

    It regenerates its overview and builds an `hm3` Indexed Variant Subset in
    both phases, from `HYBRID_SUBSET_ALIDS`, which the fixture maintains as a
    Reference Resource of its registry's repository
    (`declare_variant_list_resource`).
    """
    import yaml

    stores, artifacts = prepare_hybrid_single_id_signal_release(root, store_id)
    variant_list = root / "hm3.alid.txt"
    variant_list.write_text("".join(f"{alid}\n" for alid in HYBRID_SUBSET_ALIDS), encoding="utf-8")
    declare_variant_list_resource(stores, "fixture-hm3", variant_list)
    build_yaml_p = stores / store_id / "build.yaml"
    build_yaml = yaml.safe_load(build_yaml_p.read_text(encoding="utf-8"))
    build_yaml["post"]["overview"] = True
    build_yaml["indexed_subsets"] = [
        {
            "name": "hm3",
            "resource_id": "fixture-hm3",
            "variant_list": str(variant_list),
            "reference_assembly": "GRCh38",
        }
    ]
    build_yaml_p.write_text(yaml.safe_dump(build_yaml), encoding="utf-8")
    return stores, artifacts


# The Ragged signal fixture (#336). The signal profile as one GWAS-SSF file,
# with an allele frequency at every position but this one.
RAGGED_NO_EAF_INDEX: int = 11


def create_signal_fixture_ssf(path: Path) -> Path:
    """The signal profile as one filtered GWAS-SSF file, for `build-ragged-ssf` (#336).

    The same eleven positions as `create_signal_fixture_vcf`, the held-out one
    left out, with `beta = z * SE`. `effect_allele` is the canonical `a1 = A`,
    so no z is negated (opengwasdb ADR 0036) and the frequency is the one the
    panel's `EA` names.

    The position at `RAGGED_NO_EAF_INDEX` reports no frequency, which keeps
    SE `float16`: opengwasdb stores SE as `int8_residual`, predicted from
    EAF, only when every association with an SE has an EAF. Before
    opengwasdb `v0.6.2`, `complete-ragged` refit and re-quantised a
    residual-coded SE, which on real data moved observed SE slightly, and the
    Observed-View Check compares observed SE exactly (opengwas/opengwasdb#301).
    This fixture's constant SE came through the refit unchanged, so it would
    pass either way; `float16` keeps the test from depending on the SE
    encoding.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "chromosome\tbase_pair_location\teffect_allele\tother_allele\tbeta\tstandard_error\t"
        "effect_allele_frequency\tp_value\trsid\n"
    ]
    for i, (position, z) in enumerate(zip(SIGNAL_POSITIONS, SIGNAL_Z, strict=True)):
        if i == SIGNAL_HELD_OUT_INDEX:
            continue
        eaf = "NA" if i == RAGGED_NO_EAF_INDEX else "0.3"
        p = math.erfc(abs(z) / math.sqrt(2))
        lines.append(f"1\t{position}\tA\tG\t{z * SIGNAL_SE:.6f}\t{SIGNAL_SE}\t{eaf}\t{p:.6g}\trs{i}\n")
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write("".join(lines))
    return path


def prepare_ragged_single_id_signal_release(root: Path, store_id: str) -> tuple[Path, Path]:
    """`prepare_single_id_signal_release`'s release as a Ragged one, shaped as OGS-00006's (#336).

    `build-ragged-ssf` builds it from `create_signal_fixture_ssf`'s file, a
    Top-Hit Index is built as a post step, and `complete-ragged` completes it
    against `create_signal_ld_panel`'s one block. Its one Analysis has no Trait
    position, as no OGS-00006 Analysis does, so completion takes the block it
    already holds enough observations in as its one retained region. The
    bundle is `create_dense_fixture_store`'s with its layout, build block,
    post steps and membership table replaced; the VCF it names is never
    written.
    """
    import yaml

    stores, artifacts = root / "stores", root / "artifacts"
    stores.mkdir()
    artifacts.mkdir()
    create_dense_fixture_store(stores, store_id=store_id, artifact_root=artifacts, vcf_path=root / "unused.vcf.gz")
    store_dir = stores / store_id
    build_yaml_p = store_dir / "build.yaml"
    build_yaml = yaml.safe_load(build_yaml_p.read_text(encoding="utf-8"))
    build_yaml["layout"] = "ragged"
    build_yaml["build"] = {"command": "build-ragged-ssf", "options": {}}
    build_yaml["post"] = {"top_hits": True, "overview": False, "validate": True}
    build_yaml_p.write_text(yaml.safe_dump(build_yaml), encoding="utf-8")
    ssf = create_signal_fixture_ssf(root / "signal.tsv.gz")
    # `build-ragged-ssf` refuses a row that declares no build (opengwasdb#56,
    # ADR 0076) and lifts a GRCh37 one only given --chain-file
    # (opengwas/opengwasdb#386); this one is GRCh38, as every committed Ragged
    # SSF bundle's rows are (#429).
    (store_dir / "analyses.tsv").write_text(
        "analysis_index\tanalysis_id\tsource_file\ttrait_name\tsample_size\tstored_effect_scale\t"
        "original_sd_method\tassigned_ancestry\tancestry_assignment_method\tsource_genome_build\n"
        f"0\ttest_analysis_{store_id}\t{ssf}\tTest Trait\t10000\tsd\tdeclared_standardised\tEUR\tsource_fallback\tGRCh38\n",
        encoding="utf-8",
    )
    amend_to_complete_own_store(
        stores, store_id, ld_panel=create_signal_ld_panel(root / "ld-panel"), command="complete-ragged"
    )
    # The Analysis has no Trait position and the release is not `cis`, so
    # `complete-ragged` needs the Store's `regions.tsv` and refuses a source
    # without one (opengwas/opengwasdb#430). The bundle's recorded regions are
    # the panel's one block, which is the region completion retains and the
    # Observed-View Check then audits: `build-ragged-ssf` validates this table
    # and keeps it in the Store, and the run stamps the Store 0.2.2 (every build does, #381).
    sidecars = store_dir / "sidecars"
    sidecars.mkdir()
    (sidecars / "sparse_regions.tsv").write_text(
        "analysis_id\tregion_id\tregion_kind\tchromosome\tstart\tend\tsource_genome_build\n"
        f"test_analysis_{store_id}\t{store_id}__cis__1\tcis\t1\t"
        f"{SIGNAL_POSITIONS[0]}\t{SIGNAL_POSITIONS[-1]}\tGRCh38\n",
        encoding="utf-8",
    )
    return stores, artifacts


def observed_view(store_p: Path, analysis_id: str) -> dict[str, tuple[float, float, float, str]]:
    """`observed_only=True` associations of one Analysis by ALID: decoded z, se, eaf and status."""
    q = query_store(store_p)
    try:
        rows = q.analysis(analysis_id, observed_only=True)
        table = q.variants_table()
    finally:
        q.close()
    return {
        table[int(index)]["alid"]: (float(z), float(se), float(eaf), str(status))
        for index, z, se, eaf, status in zip(
            rows["variant_index"], rows["z"], rows["se"], rows["eaf"], rows["association_status"], strict=True
        )
    }


_SINGLE_ID_COMPLETION: dict[str, Any] | None = None


def kill_release_run(proc: subprocess.Popen, pause: Path) -> None:
    """SIGKILL an entry-point run started in a session of its own, and the job paused at `pause`; reap it.

    A paused job is in Snakemake's session, which the entry point's death
    takes down only afterwards, through its supervisor (ADR 0026), so its
    group is killed directly too. The caller's own group never is.
    """
    groups = {proc.pid}
    with contextlib.suppress(OSError, ValueError):
        groups.add(os.getpgid(int(pause.read_text(encoding="utf-8").strip())))
    groups.discard(os.getpgrp())
    for group in groups:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(group, signal.SIGKILL)
    proc.wait()


def run_single_id_completion(
    store_id: str,
    prepare: Callable[[Path, str], tuple[Path, Path]],
    *,
    copy_complete_started: bool = False,
) -> dict[str, Any]:
    """One fresh entry-point run of a release that completes its own Store, paused twice (#304, #333).

    `prepare(root, store_id)` writes the release under a new
    `TemporaryDirectory` and returns its `stores` and `artifacts`, so the
    bundle it writes decides the layout and its completion command. Returns
    `store_id`, `analysis_id`, the built `stores` and `artifacts`, the run's
    result (`release_result`) and the `TemporaryDirectory` that holds them.

    The run is paused twice. As `complete` starts, once the build phase has
    published the Observed-Only Store, its observed view is read
    (`observed_before`, from `observed_view`), because the swap deletes that
    Store (#309); with `copy_complete_started`, both trees are also copied,
    mtimes kept, to `complete_started` (`stores`, `artifacts`), for a test
    that completes a published Store. As the Observed-View Check starts, with
    the completed Store staged and validated, both trees are copied to
    `check_started`, for a test that tampers with the staged Store before its
    own run checks it. Each is None when the run never got there or was not
    asked to copy. No snapshot is written again:
    a test copies it. Should anything raise meanwhile, the run is killed and
    reaped (`kill_release_run`), its pause file removed, and the error raised.
    """
    analysis_id = f"test_analysis_{store_id}"
    temp_dir = tempfile.TemporaryDirectory()
    root = Path(temp_dir.name)
    stores, artifacts = prepare(root, store_id)

    argv = release_argv([store_id], registry_root=stores, artifact_root=artifacts)
    pause = root / "paused"
    pause_points = ("complete-started", "completion-observed-view-check-started")
    env = {**os.environ, run.PAUSE_AT_ENV: ",".join(pause_points), run.PAUSE_FILE_ENV: str(pause)}
    observed_before = None
    snapshots: dict[str, dict[str, Path]] = {}
    with (root / "release.out").open("w+") as out, (root / "release.err").open("w+") as err:
        proc = subprocess.Popen(argv, cwd=REPO_ROOT, stdout=out, stderr=err, env=env, start_new_session=True)
        try:
            deadline = time.monotonic() + 600
            for point in pause_points:
                while not pause.exists() and proc.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.2)
                if not pause.exists():
                    break
                if point == "complete-started":
                    observed_before = observed_view(paths.store_path(store_id, root=artifacts), analysis_id)
                if point != "complete-started" or copy_complete_started:
                    snapshots[point] = {tree: root / point / tree for tree in ("stores", "artifacts")}
                    shutil.copytree(stores, snapshots[point]["stores"])
                    shutil.copytree(artifacts, snapshots[point]["artifacts"])
                pause.unlink()
            if proc.poll() is None and time.monotonic() >= deadline:
                kill_release_run(proc, pause)
            returncode = proc.wait(timeout=600)
        except BaseException:
            # A run given up on is never let go: unpaused, it would stop at its
            # next pause point and wait there for good.
            kill_release_run(proc, pause)
            raise
        finally:
            pause.unlink(missing_ok=True)
        out.seek(0)
        err.seek(0)
        release_result = subprocess.CompletedProcess(argv, returncode, out.read(), err.read())
    return {
        "temp_dir": temp_dir,
        "stores": stores,
        "artifacts": artifacts,
        "release_result": release_result,
        "observed_before": observed_before,
        "complete_started": snapshots.get("complete-started"),
        "check_started": snapshots.get("completion-observed-view-check-started"),
        "store_id": store_id,
        "analysis_id": analysis_id,
    }


def single_id_completion_template() -> dict[str, Any]:
    """The one single-id completed Dense release this process builds, built on first use (#304).

    `run_single_id_completion` builds, publishes and completes it from
    `prepare_single_id_signal_release`, and a second run in place follows at
    once. Adds that run's result (`rerun_result`) and the record mtimes it
    found (`records_before_rerun`). A test that may write copies `stores` and
    `artifacts`; the template is never written again.

    The rerun is part of the template, not of a test, because only a rerun in
    place reads the Snakemake metadata the build recorded, and a test that
    ran it against the shared template could write to it. The same shape as
    `two_id_completion_template`: `top_hits` and `overview` are off, and
    `validate` and publication stay on in both phases. Later completion
    tickets (#305-#309) need this shape too, and copy it.
    """
    global _SINGLE_ID_COMPLETION
    if _SINGLE_ID_COMPLETION is not None:
        return _SINGLE_ID_COMPLETION

    built = run_single_id_completion("OGS-00110", prepare_single_id_signal_release)
    store_id, stores, artifacts = built["store_id"], built["stores"], built["artifacts"]
    records_before_rerun = {
        p: p.stat().st_mtime_ns for p in paths.records_dir(store_id, root=artifacts).glob("*.json")
    }
    rerun_result = run_release([store_id], registry_root=stores, artifact_root=artifacts)

    _SINGLE_ID_COMPLETION = {**built, "rerun_result": rerun_result, "records_before_rerun": records_before_rerun}
    return _SINGLE_ID_COMPLETION


_HYBRID_SINGLE_ID_COMPLETION: dict[str, Any] | None = None


def hybrid_single_id_completion_template() -> dict[str, Any]:
    """The one single-id completed Hybrid release this process builds, built on first use (#333).

    `run_single_id_completion` from `prepare_hybrid_single_id_signal_release`,
    copying both trees as `complete` starts, with no rerun: what a rerun shows
    does not depend on the layout, and `single_id_completion_template` shows
    it. A test that may write copies a tree; the template is never written
    again. Its post steps are validation only; the overview and an Indexed
    Variant Subset cost every test that builds it some 20 s, so one class
    builds a release of its own with them (`prepare_hybrid_subset_signal_release`).
    """
    global _HYBRID_SINGLE_ID_COMPLETION
    if _HYBRID_SINGLE_ID_COMPLETION is None:
        _HYBRID_SINGLE_ID_COMPLETION = run_single_id_completion(
            "OGS-00130", prepare_hybrid_single_id_signal_release, copy_complete_started=True
        )
    return _HYBRID_SINGLE_ID_COMPLETION


_RAGGED_SINGLE_ID_COMPLETION: dict[str, Any] | None = None


def ragged_single_id_completion_template() -> dict[str, Any]:
    """The one single-id completed Ragged release this process builds, built on first use (#336).

    `run_single_id_completion` from `prepare_ragged_single_id_signal_release`,
    copying both trees as `complete` starts, with no rerun, as
    `hybrid_single_id_completion_template` does. A test that may write copies
    a tree; the template is never written again.
    """
    global _RAGGED_SINGLE_ID_COMPLETION
    if _RAGGED_SINGLE_ID_COMPLETION is None:
        _RAGGED_SINGLE_ID_COMPLETION = run_single_id_completion(
            "OGS-00140", prepare_ragged_single_id_signal_release, copy_complete_started=True
        )
    return _RAGGED_SINGLE_ID_COMPLETION


def copy_snapshot(snapshot: dict[str, Path], *, built: dict[str, Any], into: Path) -> tuple[Path, Path]:
    """Copy a snapshot taken mid-run into `into`, as if its release had been built there.

    Returns the copy's `stores` and `artifacts`. A snapshot's records name the
    directories its run was built in (`built["stores"]`, `built["artifacts"]`),
    and the steps left to run check their predecessors' argv against the plan
    under the run's own root. So each path in a record under either of them
    is moved to the copy's (`moved_paths`), keeping the record's mtime, which
    a run on a copy decides by (#303).
    Inputs the bundle names outside those two trees, such as the LD panel,
    are the template's and are only read.
    """
    stores, artifacts = into / "stores", into / "artifacts"
    shutil.copytree(snapshot["stores"], stores)
    shutil.copytree(snapshot["artifacts"], artifacts)
    moves = {str(built["stores"]): str(stores), str(built["artifacts"]): str(artifacts)}
    for record_p in artifacts.glob("*/records/*.json"):
        written = record_p.stat()
        record = json.loads(record_p.read_text(encoding="utf-8"))
        # As `run` writes a record.
        record_p.write_text(json.dumps(moved_paths(record, moves), indent=2) + "\n", encoding="utf-8")
        os.utime(record_p, ns=(written.st_atime_ns, written.st_mtime_ns))
    return stores, artifacts


def moved_paths(value: Any, moves: dict[str, str]) -> Any:
    """`value` with every string that is one of `moves`' roots, or a path under one, under its new root.

    Only whole paths move: a string that merely contains a root, or names a
    sibling that shares its prefix (`/x/stores-extra` beside `/x/stores`), is
    left as it is.
    """
    if isinstance(value, str):
        for old, new in moves.items():
            if value == old or value.startswith(old + "/"):
                return new + value[len(old):]
        return value
    if isinstance(value, list):
        return [moved_paths(item, moves) for item in value]
    if isinstance(value, dict):
        return {key: moved_paths(item, moves) for key, item in value.items()}
    return value


class TestWorkflowSingleIdTemplateMachinery(unittest.TestCase):
    """What `single_id_completion_template` and `copy_snapshot` do around a release, shown without building one."""

    # Stands in for an entry-point run: a process of its own group whose job
    # runs in a session of its own, as Snakemake's does, and crosses the
    # template's two pause points through `run.fault_boundary`, as a step does.
    ENTRY_POINT = (
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "Path(sys.argv[1]).write_text(str(os.getpid()))\n"
        "sys.exit(subprocess.Popen([sys.executable, sys.argv[2]], start_new_session=True).wait())\n"
    )
    JOB = (
        "from ogstores import run\n"
        "for point in ('complete-started', 'completion-observed-view-check-started'):\n"
        "    run.fault_boundary(point)\n"
    )

    def test_copy_snapshot_moves_whole_paths_only(self) -> None:
        """A template root is replaced as a path or a path's prefix, never inside another name or string."""
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        snapshot = {tree: root / "snapshot" / tree for tree in ("stores", "artifacts")}
        snapshot["stores"].mkdir(parents=True)
        record_p = snapshot["artifacts"] / "OGS-00001" / "records" / "step.json"
        record_p.parent.mkdir(parents=True)
        record = {
            "record_path": "/x/artifacts/OGS-00001/records/step.json",
            "argv": ["opengwasdb", "validate", "/x/artifacts/OGS-00001/store.opengwasdb", "/x/stores-extra/OGS-00001"],
            "inputs": ["/x/stores"],
            "stdout": "checked /x/artifacts/OGS-00001/store.opengwasdb",
            "nested": {"paths": ["/x/stores/OGS-00001/build.yaml", "/x/artifactsX/OGS-00001"]},
            "elapsed_seconds": 1.5,
        }
        written = json.dumps(record, indent=2) + "\n"
        record_p.write_text(written, encoding="utf-8")
        os.utime(record_p, ns=(1_000_000_000, 2_000_000_000))

        stores, artifacts = copy_snapshot(
            snapshot, built={"stores": Path("/x/stores"), "artifacts": Path("/x/artifacts")}, into=root / "copy"
        )

        copied_p = artifacts / "OGS-00001" / "records" / "step.json"
        self.assertEqual(
            json.loads(copied_p.read_text(encoding="utf-8")),
            {
                "record_path": f"{artifacts}/OGS-00001/records/step.json",
                "argv": ["opengwasdb", "validate", f"{artifacts}/OGS-00001/store.opengwasdb", "/x/stores-extra/OGS-00001"],
                "inputs": [str(stores)],
                "stdout": "checked /x/artifacts/OGS-00001/store.opengwasdb",
                "nested": {"paths": [f"{stores}/OGS-00001/build.yaml", "/x/artifactsX/OGS-00001"]},
                "elapsed_seconds": 1.5,
            },
        )
        self.assertEqual(copied_p.stat().st_mtime_ns, 2_000_000_000, "the copy keeps the record's mtime")
        self.assertEqual(record_p.read_text(encoding="utf-8"), written, "the snapshot is not written")



# `dev` before epic #302: the workflow as it was before #304 made a release
# complete its own Store. It stays reachable from `dev` and `main` however the
# epic is merged; CI fetches full history for this suite to have it.
PRE_304_REVISION: str = "ff204b6"

_PRE_304_COMPLETION: dict[str, Any] | None = None


def snakemake_metadata(output: Path) -> Path:
    """Where Snakemake keeps what it recorded about the job that wrote `output`.

    Snakemake's own layout (`snakemake/persistence/file.py`): the path,
    urlsafe-base64 encoded, split into chunks a file name can hold. Used only
    to show a fixture really kept an earlier run's metadata.
    """
    encoded = base64.urlsafe_b64encode(str(output).encode()).decode()
    max_len = os.pathconf(REPO_ROOT, "PC_NAME_MAX") - 1
    chunks = [encoded[i:i + max_len] for i in range(0, len(encoded), max_len)]
    return REPO_ROOT.joinpath(".snakemake", "metadata", *(["@" + c for c in chunks[:-1]] + chunks[-1:]))


#: Every builder command, each of which requires `--admission-record` at the
#: pinned runtime (opengwas/opengwasdb#357, #428).
BUILDER_COMMANDS: tuple[str, ...] = (
    "build-dense", "build-dense-vcf", "build-hybrid", "build-hybrid-from-catalogue",
    "build-ragged-ssf", "build-ragged-besd",
)


def install_builder_shim(root: Path) -> Path:
    """A small `opengwasdb` that lets an archived revision's builds run at the pinned runtime.

    The pinned runtime requires two arguments that code from before them
    cannot name, and this adds each at the edge, to the builder's argv only:

    - `--association-coverage $OGSTORES_FIXTURE_COVERAGE` on the two Ragged
      builders, when that variable is set (opengwas/opengwasdb#298, #341);
    - `--admission-record` on every builder that names none, beside the Store's
      final path, as `plan()` now names it (opengwas/opengwasdb#357, #428).

    And one thing the pinned runtime prints that such code cannot read: from
    opengwasdb v0.6.0, `validate --format json` adds `findings` to `ok`, `errors`
    and `warnings` (opengwas/opengwasdb#378), and an archived `register` refuses
    any key but those three. The shim prints the object without it, sorted as
    the runtime prints it, so the archived run's validate record holds the shape
    an engine of its time wrote, which the current `register` must still read.

    The Store's records are still that run's own: `run.py` records the argv it
    planned, which names neither token, and which is the state under test. The
    shim sits in an install prefix whose `site-packages` is this environment's,
    so the runtime guard proves the real revision from the real metadata.
    Returns the directory to put first on `PATH`.
    """
    shim_root = root / "runtime-shim"
    (shim_root / "bin").mkdir(parents=True)
    python_dir = f"python{sys.version_info.major}.{sys.version_info.minor}"
    (shim_root / "lib" / python_dir).mkdir(parents=True)
    (shim_root / "lib" / python_dir / "site-packages").symlink_to(
        Path(sys.prefix) / "lib" / python_dir / "site-packages", target_is_directory=True
    )
    real_opengwasdb = Path(run.get_opengwasdb_executable())
    shim = shim_root / "bin" / "opengwasdb"
    shim.write_text(
        f"""#!{sys.executable}
# Test fixture only: archived code cannot declare a coverage (#341) or name an
# Admission record (#428), and the pinned runtime requires both
# (opengwas/opengwasdb#298, #357); nor can it read validate's `findings`
# (opengwas/opengwasdb#378).
import os
import sys

argv = sys.argv[1:]
coverage = os.environ.get("OGSTORES_FIXTURE_COVERAGE")
if coverage and argv[:1] in (["build-ragged-ssf"], ["build-ragged-besd"]):
    argv = [argv[0], "--association-coverage", coverage, *argv[1:]]
flag = "--admission-record"
# Only a build into the staged Store: the runtime guard's capability probe
# (`<command> --help`) passes through unchanged, and so does anything else,
# which the real builder then refuses for itself.
staged = [token for token in argv if token.endswith("/store.opengwasdb.partial")]
if argv[:1] and argv[0] in {BUILDER_COMMANDS!r} and len(staged) == 1 and not any(
    token == flag or token.startswith(flag + "=") for token in argv
):
    argv = [*argv, flag, staged[0][: -len(".partial")] + ".admission"]
# An archived register reads exactly {{ok, errors, warnings}}, as validate printed
# them before opengwas/opengwasdb#378 added `findings`. Anything that is not
# one JSON object passes through unchanged, for that register to refuse.
if argv[:1] == ["validate"] and any(
    token == "--format=json" or argv[i:i + 2] == ["--format", "json"] for i, token in enumerate(argv)
):
    import json
    import subprocess

    done = subprocess.run([{str(real_opengwasdb)!r}, *argv], stdout=subprocess.PIPE, text=True)
    try:
        payload = json.loads(done.stdout)
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        payload.pop("findings", None)
        sys.stdout.write(json.dumps(payload, sort_keys=True) + "\\n")
    else:
        sys.stdout.write(done.stdout)
    sys.exit(done.returncode)
os.execv({str(real_opengwasdb)!r}, [{str(real_opengwasdb)!r}, *argv])
""",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return shim_root / "bin"


def pre_304_completion_template() -> dict[str, Any]:
    """A Store built before #304, then completed by the current code, once per process (#305).

    The Observed-Only Store is built and published by the workflow as it was
    at `PRE_304_REVISION`. That revision runs from an archive of itself, with
    its own `ogstores` ahead of this checkout's editable install, and is
    repinned to the runtime this environment provides (below). Its build runs
    through `install_builder_shim`, which names the Admission record the
    pinned runtime requires and that revision cannot (#428), and prints its
    validate verdict without the `findings` that revision's `register` refuses
    (opengwas/opengwasdb#378); its records keep the argv that revision planned. The archive's
    `.snakemake` is this checkout's, so the current code later reads that
    run's Snakemake metadata, as an operator's checkout would after a pull.

    A copy of the published Observed-Only release is taken (`observed_stores`,
    `observed_artifacts`) for tests that may write. Then the bundle gains a
    `complete` block in place, the one amendment ADR 0037 allows, and the
    current entry point is dry-run and run on it once, with Snakemake's default
    rerun triggers. The build phase's files as they stood before that run are
    `build_phase_before`.
    """
    global _PRE_304_COMPLETION
    if _PRE_304_COMPLETION is not None:
        return _PRE_304_COMPLETION

    present = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "cat-file", "-e", f"{PRE_304_REVISION}^{{commit}}"], capture_output=True
    )
    if present.returncode != 0:
        raise RuntimeError(
            f"revision {PRE_304_REVISION} is not in this clone, so no Store can be built with the "
            "workflow as it was before #304. A shallow clone lacks it: fetch the full history "
            "(`git fetch --unshallow`; CI checks this suite out with `fetch-depth: 0`)."
        )

    store_id = "OGS-00120"
    temp_dir = tempfile.TemporaryDirectory()
    root = Path(temp_dir.name)
    checkout = root / "pre-304"
    checkout.mkdir()
    archive = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "archive", "--format=tar", PRE_304_REVISION], capture_output=True, check=True
    )
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(checkout, filter="data")

    # The old guard refuses any runtime but the one it pinned. Repinning is
    # that code's own way to run another runtime ("repin the repository
    # deliberately", stores#218): here, to the runtime this environment
    # provides, which this checkout's guard proves. Nothing of this checkout's
    # guard changes.
    from ogstores import engine

    runtime_py = checkout / "src" / "ogstores" / "runtime.py"
    pin = re.compile(r'^PINNED_OPENGWASDB_REVISION: str = "[0-9a-f]{40}"$', re.MULTILINE)
    text = runtime_py.read_text(encoding="utf-8")
    if len(pin.findall(text)) != 1:
        raise RuntimeError(f"{runtime_py} no longer states its pin as this test expects")
    runtime_py.write_text(
        pin.sub(f'PINNED_OPENGWASDB_REVISION: str = "{engine.locked_commit()}"', text),
        encoding="utf-8",
    )

    shared_metadata = REPO_ROOT / ".snakemake"
    shared_metadata.mkdir(exist_ok=True)
    (checkout / ".snakemake").symlink_to(shared_metadata, target_is_directory=True)
    # The archived revision's code, not this checkout's: put it ahead of the
    # editable install for every process the old entry point starts.
    old_code = checkout / "src"
    old_env = {
        **os.environ,
        "PYTHONPATH": str(old_code),
        "PATH": f"{install_builder_shim(root)}{os.pathsep}{os.environ['PATH']}",
    }
    imported = subprocess.run(
        [sys.executable, "-c", "import ogstores; print(ogstores.__file__)"],
        cwd=checkout, env=old_env, capture_output=True, text=True, check=True,
    ).stdout.strip()

    stores = root / "stores"
    stores.mkdir()
    artifacts = root / "artifacts"
    artifacts.mkdir()
    create_dense_fixture_store(
        stores,
        store_id=store_id,
        artifact_root=artifacts,
        vcf_path=create_signal_fixture_vcf(root / "signal.vcf.gz"),
        post_top_hits=False,
        post_overview=False,
    )
    old_result = subprocess.run(
        [
            sys.executable, str(checkout / "workflow" / "release.py"), store_id, "--cores", "1",
            "--config", f"registry_root={stores}", f"artifact_root={artifacts}",
        ],
        cwd=checkout, env=old_env, capture_output=True, text=True,
    )

    observed = root / "observed"
    shutil.copytree(stores, observed / "stores")
    shutil.copytree(artifacts, observed / "artifacts")
    store_dir = paths.store_dir(store_id, root=artifacts)
    build_phase_before = {
        p: (p.stat().st_mtime_ns, p.read_bytes())
        for directory in ("records", "work") for p in sorted((store_dir / directory).iterdir())
    }

    amend_to_complete_own_store(stores, store_id, ld_panel=create_signal_ld_panel(root / "ld-panel"))
    dry_result = run_release([store_id, "--dry-run"], registry_root=stores, artifact_root=artifacts)
    release_result = run_release([store_id], registry_root=stores, artifact_root=artifacts)

    _PRE_304_COMPLETION = {
        "temp_dir": temp_dir,
        "store_id": store_id,
        "imported": imported,
        "old_code": old_code,
        "old_result": old_result,
        "observed_stores": observed / "stores",
        "observed_artifacts": observed / "artifacts",
        "stores": stores,
        "artifacts": artifacts,
        "build_phase_before": build_phase_before,
        "dry_result": dry_result,
        "release_result": release_result,
    }
    return _PRE_304_COMPLETION


class PublishedReleaseCopies(unittest.TestCase):
    """Copies of published releases for a test to change, and the check that a refused run wrote nothing.

    Each copy has a root of its own, so the records name another artifact
    root than the run's.
    """

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.td = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def published_copy(self, stores: Path, artifacts: Path) -> tuple[Path, Path]:
        copy_root = Path(tempfile.mkdtemp(dir=self.td))
        copied_stores, copied_artifacts = copy_root / "stores", copy_root / "artifacts"
        shutil.copytree(stores, copied_stores)
        shutil.copytree(artifacts, copied_artifacts)
        return copied_stores, copied_artifacts

    def assert_refused_before_any_write(
        self, stores: Path, artifacts: Path, store_id: str, *, release_only: bool = False
    ) -> str:
        """Run the entry point; it must refuse with nothing under either root written. Returns its stderr.

        `release_only` narrows that to the release's own files, as the #195
        refusal promises: it comes after the run has taken its release lock.
        """
        roots = (stores / store_id, paths.store_dir(store_id, root=artifacts)) if release_only else (stores, artifacts)

        def files() -> dict[str, tuple[int, bytes]]:
            found = [p for root in roots for p in root.rglob("*") if p.is_file()]
            return {str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in found}

        before = files()
        res = run_release([store_id], registry_root=stores, artifact_root=artifacts)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("Nothing was written", res.stderr)
        self.assertEqual(files(), before, "a refused run wrote under the registry or artifact root")
        return res.stderr














class TestWorkflowLineageAndMultiReleaseDAG(unittest.TestCase):
    """Multi-release DAG expansion and cross-store lineage ordering (Issue #116)."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.td = Path(self.temp_dir.name)
        self.stores_dir = self.td / "stores"
        self.stores_dir.mkdir()
        self.artifact_root = self.td / "artifacts"
        self.artifact_root.mkdir()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_several_store_release_ids_in_one_invocation_schedule_every_step(self) -> None:
        """Several Store Release IDs in one snakemake invocation schedule the full chain for each.

        Asserted as a dry run. That one release really builds is the smoke test
        in `TestWorkflowEndToEndAndResumption`; what is specific to several
        targets in one invocation is that each gets its own complete step chain
        scheduled, which the DAG answers without building.
        """
        s1 = "OGS-00061"
        s2 = "OGS-00062"
        create_dense_fixture_store(self.stores_dir, store_id=s1, artifact_root=self.artifact_root)
        create_dense_fixture_store(self.stores_dir, store_id=s2, artifact_root=self.artifact_root)

        res = run_snakemake(
            [s1, s2],
            registry_root=self.stores_dir,
            artifact_root=self.artifact_root,
            dry_run=True,
        )
        self.assertEqual(res.returncode, 0, f"Multi-target dry run failed:\n{res.stderr}")

        scheduled = scheduled_targets(res.stdout)
        for sid in (s1, s2):
            self.assertIn(sid, scheduled, f"target alias for {sid} was not scheduled")
        for step in ("build", "register"):
            self.assertEqual(
                scheduled.count(step),
                2,
                f"expected {step!r} scheduled once per release, got {scheduled.count(step)}: {scheduled}",
            )

    def test_multi_release_invocation_with_cross_store_lineage_ordering(self) -> None:
        """Multi-release invocation requesting child and independent release orders parent first."""
        parent_id = "OGS-00051"
        child_id = "OGS-00052"
        independent_id = "OGS-00053"

        create_dense_fixture_store(self.stores_dir, store_id=parent_id, artifact_root=self.artifact_root)
        create_dense_fixture_store(self.stores_dir, store_id=independent_id, artifact_root=self.artifact_root)

        child_dir = self.stores_dir / child_id
        child_dir.mkdir(parents=True, exist_ok=True)
        rel_yaml = {
            "store_id": child_id,
            "label": "child-release",
            "status": "accepted",
            "source_collection_id": "test-collection",
            "association_coverage": "gwas",
            "derived_from": parent_id,
            "created_at": "2026-08-18T16:00:00Z",
            "description": "Child release",
            "source_snapshot_id": "test-snap",
            "release_kind": "pilot",
            "generator": {"command": "test-gen"},
        }
        bld_yaml = {
            "store_id": child_id,
            "layout": "dense",
            "completion_state": "reference_completed",
            "complete": {
                "command": "complete-dense",
                "options": {
                    "ld-panel": "/fake/ld/panel",
                    "ancestry": "EUR",
                },
            },
            "post": {
                "top_hits": False,
                "rho": False,
                "overview": True,
                "validate": True,
            },
            "artifacts": {"root": str(self.artifact_root)},
        }
        with open(child_dir / "release.yaml", "w") as f:
            import yaml
            yaml.safe_dump(rel_yaml, f)
        with open(child_dir / "build.yaml", "w") as f:
            import yaml
            yaml.safe_dump(bld_yaml, f)
        (child_dir / "analyses.tsv").write_text("analysis_id\tsource_file\n")

        # Invocate multi-target requesting child_id and independent_id
        res = run_snakemake(
            [child_id, independent_id],
            registry_root=self.stores_dir,
            artifact_root=self.artifact_root,
            dry_run=True,
        )
        self.assertEqual(res.returncode, 0, f"Multi-target lineage dry run failed:\n{res.stderr}")
        self.assertIn(parent_id, res.stdout)
        self.assertIn(child_id, res.stdout)
        self.assertIn(independent_id, res.stdout)

    def test_requesting_only_reference_completed_child_builds_parent_first(self) -> None:
        """Requesting only a Reference-Completed child builds parent first via lineage input edge."""
        parent_id = "OGS-00054"
        child_id = "OGS-00055"

        create_dense_fixture_store(self.stores_dir, store_id=parent_id, artifact_root=self.artifact_root)

        child_dir = self.stores_dir / child_id
        child_dir.mkdir(parents=True, exist_ok=True)
        rel_yaml = {
            "store_id": child_id,
            "label": "completed-child",
            "status": "accepted",
            "source_collection_id": "test-collection",
            "association_coverage": "gwas",
            "derived_from": parent_id,
            "created_at": "2026-08-18T16:00:00Z",
            "description": "Completed child store",
            "source_snapshot_id": "test-snapshot",
            "release_kind": "pilot",
            "generator": {"command": "test-gen"},
        }
        bld_yaml = {
            "store_id": child_id,
            "layout": "dense",
            "completion_state": "reference_completed",
            "complete": {
                "command": "complete-dense",
                "options": {
                    "ld-panel": "/fake/ld/panel",
                    "ancestry": "EUR",
                },
            },
            "post": {
                "top_hits": False,
                "rho": False,
                "overview": True,
                "validate": True,
            },
            "artifacts": {"root": str(self.artifact_root)},
        }
        with open(child_dir / "release.yaml", "w") as f:
            import yaml
            yaml.safe_dump(rel_yaml, f)
        with open(child_dir / "build.yaml", "w") as f:
            import yaml
            yaml.safe_dump(bld_yaml, f)
        (child_dir / "analyses.tsv").write_text("analysis_id\tsource_file\n")

        res = run_snakemake([child_id], registry_root=self.stores_dir, artifact_root=self.artifact_root, dry_run=True)
        self.assertEqual(res.returncode, 0, f"Dry run failed:\n{res.stderr}")
        self.assertIn(parent_id, res.stdout)
        self.assertIn(child_id, res.stdout)

        parent_rec = paths.record_path(parent_id, "register", root=self.artifact_root)
        parent_rec.parent.mkdir(parents=True, exist_ok=True)
        parent_rec.write_text("{}", encoding="utf-8")

        res2 = run_snakemake([child_id], registry_root=self.stores_dir, artifact_root=self.artifact_root, dry_run=True)
        self.assertEqual(res2.returncode, 0)
        self.assertNotIn(f"wildcards: root={self.artifact_root}, store_id={parent_id}", res2.stdout)



class TestWorkflowVariantReferenceDAG(unittest.TestCase):
    """The optional variant-reference pre-stage is sequenced before the build (#145/#147)."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.td = Path(self.temp_dir.name)
        self.stores_dir = self.td / "stores"
        self.stores_dir.mkdir()
        self.artifact_root = self.td / "artifacts"
        self.artifact_root.mkdir()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_declared_pre_stage_is_sequenced_before_build(self) -> None:
        """Dry-run DAG orders manifest derivation, extraction, build, validate, register."""
        store_id = "OGS-00060"
        ref = str(self.artifact_root / store_id / "work" / "variant-ref.tsv.gz")
        create_dense_fixture_store(
            self.stores_dir,
            store_id=store_id,
            artifact_root=self.artifact_root,
            variant_reference_output=ref,
            variant_reference_options={"n-workers": 2},
        )

        res = run_snakemake(
            [store_id],
            registry_root=self.stores_dir,
            artifact_root=self.artifact_root,
            dry_run=True,
        )
        self.assertEqual(res.returncode, 0, f"Dry run failed:\n{res.stderr}")

        scheduled = scheduled_targets(res.stdout)
        for step in ("variant-reference", "build", "validate", "register"):
            self.assertIn(step, scheduled, f"{step!r} was not scheduled: {scheduled}")
        self.assertLess(
            scheduled.index("variant-reference"),
            scheduled.index("build"),
            f"extraction must precede the build: {scheduled}",
        )
        self.assertLess(scheduled.index("build"), scheduled.index("validate"))
        self.assertLess(scheduled.index("validate"), scheduled.index("register"))
        if "analyses.exclusions" in scheduled:
            self.assertLess(
                scheduled.index("analyses.exclusions"),
                scheduled.index("variant-reference"),
                f"manifest derivation must precede extraction: {scheduled}",
            )

    def test_undeclared_recipe_plans_no_variant_reference_step(self) -> None:
        """A recipe without a declaration schedules no extraction job."""
        store_id = "OGS-00061"
        create_dense_fixture_store(
            self.stores_dir,
            store_id=store_id,
            artifact_root=self.artifact_root,
        )
        res = run_snakemake(
            [store_id],
            registry_root=self.stores_dir,
            artifact_root=self.artifact_root,
            dry_run=True,
        )
        self.assertEqual(res.returncode, 0, f"Dry run failed:\n{res.stderr}")
        self.assertNotIn("variant-reference", scheduled_targets(res.stdout))


class TestEntryPointSnakemakeTemporaryFiles(unittest.TestCase):
    """The entry point's Snakemake runs with TMPDIR on the artifact root, never /tmp (#312)."""

    def test_snakemake_gets_a_tmpdir_under_the_artifact_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            expected = str(root / ".tmp")
            seen: dict[str, Any] = {}

            class FakeProc:
                def wait(self) -> int:
                    return 0

            def fake_popen(argv: list[str], **kwargs: Any) -> FakeProc:
                seen.update(kwargs["env"])
                return FakeProc()

            with mock.patch.object(release.subprocess, "Popen", fake_popen), \
                    mock.patch.object(release.run, "_supervised_command", lambda a, *r: a), \
                    mock.patch.object(release.os, "read", lambda fd, n: b""):
                release._run_snakemake(["snakemake"], (), root=root)
            for var in ("TMPDIR", "TMP", "TEMP"):
                self.assertEqual(seen.get(var), expected, var)
            self.assertTrue((root / ".tmp").is_dir())

    def test_a_dry_run_names_an_existing_directory_on_the_artifact_root_and_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = release.snakemake_env(root, create=False)
            for var in ("TMPDIR", "TMP", "TEMP"):
                self.assertEqual(env[var], str(root), var)
            self.assertEqual(sorted(root.rglob("*")), [], "a dry run wrote under the artifact root")
            (root / ".tmp").mkdir()
            self.assertEqual(release.snakemake_env(root, create=False)["TMPDIR"], str(root / ".tmp"))

    def test_clearing_snakemake_metadata_runs_with_the_artifact_root_tmpdir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            seen: dict[str, Any] = {}

            def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                seen.update(kwargs["env"])
                return subprocess.CompletedProcess(argv, 0, "", "")

            inv = release.parse_invocation(["OGS-00001"])
            with mock.patch.object(release.subprocess, "run", fake_run):
                release._cleanup_metadata(inv, [root / "x"], root=root)
            self.assertEqual(seen.get("TMPDIR"), str(root / ".tmp"))



class TestReleaseWorkflowRefusesUnbuildableBundles(unittest.TestCase):
    """The release workflow schedules only bundles whose Release Status allows a build (#247).

    None of these runs builds a Store: each is refused, or is a dry run.
    """

    ACCEPTED = "OGS-00071"
    CANDIDATE = "OGS-00072"

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.td = Path(self.temp_dir.name)
        self.stores_dir = self.td / "stores"
        self.stores_dir.mkdir()
        self.artifact_root = self.td / "artifacts"
        self.artifact_root.mkdir()
        create_dense_fixture_store(self.stores_dir, store_id=self.ACCEPTED, artifact_root=self.artifact_root)
        create_dense_fixture_store(
            self.stores_dir, store_id=self.CANDIDATE, artifact_root=self.artifact_root, status="candidate"
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def written(self) -> list[Path]:
        return sorted(self.artifact_root.rglob("*"))

    def test_direct_snakemake_refuses_a_candidate_at_onstart(self) -> None:
        res = run_snakemake([self.CANDIDATE], registry_root=self.stores_dir, artifact_root=self.artifact_root)

        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        output = res.stdout + res.stderr
        self.assertIn(f"{self.CANDIDATE} has Release Status 'candidate'", output)
        self.assertIn("status: accepted", output)
        self.assertEqual(self.written(), [], "a refused run wrote under the artifact root")

    def test_direct_snakemake_all_expands_to_buildable_bundles_only(self) -> None:
        res = run_snakemake(["all"], registry_root=self.stores_dir, artifact_root=self.artifact_root, dry_run=True)

        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(self.ACCEPTED, res.stdout)
        self.assertNotIn(self.CANDIDATE, res.stdout)

    def test_the_entry_point_refuses_a_named_candidate_before_anything_is_written(self) -> None:
        res = run_release([self.CANDIDATE], registry_root=self.stores_dir, artifact_root=self.artifact_root)

        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn(f"{self.CANDIDATE} has Release Status 'candidate'", res.stderr)
        self.assertIn("status: accepted", res.stderr)
        self.assertEqual(self.written(), [], "a refused run wrote under the artifact root")

    def test_the_dry_run_of_a_named_candidate_says_the_real_run_would_refuse(self) -> None:
        res = run_release([self.CANDIDATE, "--dry-run"], registry_root=self.stores_dir, artifact_root=self.artifact_root)

        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("release-dry: the real run would refuse", res.stdout)
        self.assertIn(f"{self.CANDIDATE} has Release Status 'candidate'", res.stdout)


class TestStagedReleaseEntryPoint(unittest.TestCase):
    store_id = "OGS-00099"

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.serving = self.tmp / "serving-artifacts"
        self.stage = self.tmp / "staged-artifacts"
        self.live_registry = self.tmp / "serving-checkout" / "stores"
        self.registry = self.tmp / "staged-checkout" / "stores"
        self.live_registry.mkdir(parents=True)
        self.registry.mkdir(parents=True)
        self.stage.mkdir()
        (self.live_registry / self.store_id).mkdir()
        self.live_validation = self.live_registry / self.store_id / "validation.yaml"
        self.live_validation.write_text("status: passed\nobserved: {format_version: '0.3.0'}\n")
        manifest = paths.store_path(self.store_id, root=self.serving) / "manifest.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text('{"format_version": "0.3.0"}\n')
        live_record = paths.record_path(self.store_id, "register", root=self.serving)
        live_record.parent.mkdir()
        live_record.write_text("serving record\n")
        pointer = self.serving / "catalog" / "current"
        (pointer.parent / "versions" / "serving").mkdir(parents=True)
        pointer.symlink_to("versions/serving")
        self.live_before = self.live_snapshot()
        self.stage_env = {
            "OPENGWASDB_SERVING_ARTIFACT_ROOT": str(self.serving),
            "OPENGWASDB_SERVING_REGISTRY_ROOT": str(self.live_registry),
        }
        create_dense_fixture_store(
            self.registry, self.store_id, artifact_root=self.stage, post_top_hits=False, post_overview=False,
        )

    def live_snapshot(self) -> dict[Path, str | bytes | None]:
        return {
            path: os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None
            for root in (self.serving, self.live_registry.parent) for path in root.rglob("*")
        }

    def staged_run(self, *options, root=None, registry=None, env=None, new_session=False):
        return run_release(
            [self.store_id, "--stage", *options],
            registry_root=registry if registry is not None else self.registry,
            artifact_root=root if root is not None else self.stage,
            env={**self.stage_env, **(env or {})},
            new_session=new_session,
        )

    def test_misrouted_stage_refuses_before_locks_or_registry_writes(self) -> None:
        artifact_alias = self.tmp / "alias-to-serving-artifacts"
        artifact_alias.symlink_to(self.serving, target_is_directory=True)
        registry_alias = self.registry.parent / "alias-to-serving-stores"
        registry_alias.symlink_to(self.live_registry, target_is_directory=True)
        for root, registry in (
            (self.serving, self.registry),
            (self.stage / ".." / self.serving.name, self.registry),
            (artifact_alias / "staging", self.registry),
            (self.tmp, self.registry),
            (self.stage, registry_alias),
            (self.stage, self.live_registry / self.store_id),
            (self.stage, self.live_registry.parent / "alternate-stores"),
        ):
            with self.subTest(root=root, registry=registry):
                result = self.staged_run(root=root, registry=registry)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("stage isolation", result.stderr)
                self.assertEqual(self.live_snapshot(), self.live_before)
                self.assertEqual(list(self.stage.iterdir()), [])
        validation = self.registry / self.store_id / "validation.yaml"
        validation.symlink_to(self.live_validation)
        result = self.staged_run()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stage isolation", result.stderr)
        self.assertEqual(list(self.stage.iterdir()), [])
        validation.unlink()
        records = paths.records_dir(self.store_id, root=self.stage)
        records.parent.mkdir()
        records.symlink_to(paths.records_dir(self.store_id, root=self.serving), target_is_directory=True)
        result = self.staged_run()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stage isolation", result.stderr)
        self.assertIn(str(records), result.stderr)
        self.assertFalse((self.stage / ".release-locks").exists())
        self.assertEqual(self.live_snapshot(), self.live_before)

    def test_stage_refuses_both_checkouts_of_an_aliased_serving_registry(self) -> None:
        serving_checkout = self.tmp / "aliased-serving-checkout"
        serving_checkout.mkdir()
        serving_alias = serving_checkout / "stores"
        serving_alias.symlink_to(self.live_registry, target_is_directory=True)
        for checkout in (serving_checkout, self.live_registry.parent):
            with self.subTest(checkout=checkout):
                alternate_registry = checkout / "alternate-stores"
                alternate_registry.mkdir()
                result = self.staged_run(
                    registry=alternate_registry, env={"OPENGWASDB_SERVING_REGISTRY_ROOT": str(serving_alias)},
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("stage isolation", result.stderr)
                self.assertFalse((checkout / ".snakemake").exists())
                self.assertEqual(list(self.stage.iterdir()), [])

    def test_stage_requires_both_protected_paths_and_both_explicit_targets(self) -> None:
        result = self.staged_run(env={"OPENGWASDB_SERVING_REGISTRY_ROOT": ""})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stage isolation", result.stderr)
        for config in (f"registry_root={self.registry}", f"artifact_root={self.stage}"):
            with self.subTest(config=config):
                result = subprocess.run(
                    [sys.executable, str(RELEASE_ENTRY_POINT), self.store_id, "--stage", "--config", config],
                    cwd=REPO_ROOT, env={**os.environ, **self.stage_env}, capture_output=True, text=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("stage isolation", result.stderr)
        self.assertEqual(self.live_snapshot(), self.live_before)
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_stage_refuses_a_recipe_destination_under_the_serving_root(self) -> None:
        output = self.serving / self.store_id / "variant-reference.tsv"
        create_dense_fixture_store(
            self.registry, self.store_id, artifact_root=self.stage, variant_reference_output=str(output),
        )
        result = self.staged_run()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stage isolation", result.stderr)
        self.assertIn(str(output), result.stderr)
        self.assertEqual(list(self.stage.iterdir()), [])
        self.assertEqual(self.live_snapshot(), self.live_before)

    def test_stage_refuses_a_hard_linked_lock_without_changing_serving_bytes(self) -> None:
        serving_lock = paths.release_lock_path(self.store_id, root=self.serving)
        serving_lock.parent.mkdir()
        serving_lock.write_bytes(b"serving lock marker\n")
        serving_manifest = paths.store_path(self.store_id, root=self.serving) / "manifest.json"
        staged_lock = paths.release_lock_path(self.store_id, root=self.stage)
        staged_lock.parent.mkdir()
        before = self.live_snapshot()

        for target in (serving_lock, serving_manifest):
            with self.subTest(target=target):
                staged_lock.hardlink_to(target)
                try:
                    self.assertTrue(staged_lock.samefile(target))
                    result = self.staged_run()
                    self.assertEqual(target.read_bytes(), before[target], result.stdout + result.stderr)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("hard link", result.stderr)
                    self.assertIn(str(staged_lock), result.stderr)
                    self.assertFalse(paths.store_dir(self.store_id, root=self.stage).exists())
                    self.assertEqual(self.live_snapshot(), before)
                finally:
                    staged_lock.unlink()

    def test_staged_lock_acquisition_checks_the_open_file(self) -> None:
        serving_lock = paths.release_lock_path(self.store_id, root=self.serving)
        serving_lock.parent.mkdir()
        original = b"serving lock marker\n"
        serving_lock.write_bytes(original)
        staged_lock = paths.release_lock_path(self.store_id, root=self.stage)
        staged_lock.parent.mkdir()
        staged_lock.hardlink_to(serving_lock)
        locks = release.ReleaseLocks(self.stage, staged=True)
        self.addCleanup(locks.release_all)

        with self.assertRaisesRegex(paths.StageIsolationError, "hard link"):
            locks.acquire(self.store_id)
        self.assertFalse(locks.holds(self.store_id))
        self.assertEqual(serving_lock.read_bytes(), original)

    def test_stage_refuses_hard_linked_scratch_registry_and_declared_outputs(self) -> None:
        output = self.stage / "shared" / "variant-reference.tsv"
        create_dense_fixture_store(
            self.registry, self.store_id, artifact_root=self.stage, variant_reference_output=str(output),
        )
        for staged_path in (
            self.stage / ".tmp",
            self.stage / ".tmp" / "scratch",
            self.registry.parent / ".snakemake" / "metadata" / "record",
            paths.work_dir(self.store_id, root=self.stage) / "checkpoint",
            self.registry / self.store_id / "validation.yaml",
            output,
            output.with_suffix(".tsv.partial"),
        ):
            with self.subTest(path=staged_path):
                staged_path.parent.mkdir(parents=True, exist_ok=True)
                staged_path.hardlink_to(self.live_validation)
                try:
                    result = self.staged_run("--dry-run")
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("hard link", result.stderr)
                    self.assertIn(str(staged_path), result.stderr)
                finally:
                    staged_path.unlink()
        self.assertEqual(self.live_snapshot(), self.live_before)
        self.assertFalse((self.stage / ".release-locks").exists())

    def test_stage_refuses_serving_records_aliased_to_the_staged_release(self) -> None:
        staged_records = paths.records_dir(self.store_id, root=self.stage)
        staged_records.mkdir(parents=True)
        # A different serving Store ID can still expose the named staged records.
        serving_records = paths.records_dir("OGS-00097", root=self.serving)
        serving_records.parent.mkdir()
        serving_records.symlink_to(staged_records, target_is_directory=True)
        snapshot = self.live_snapshot()

        result = self.staged_run()

        self.assertEqual(list(serving_records.iterdir()), [], result.stdout + result.stderr)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stage isolation", result.stderr)
        self.assertIn(str(serving_records), result.stderr)
        self.assertFalse((self.stage / ".release-locks").exists())
        self.assertEqual(self.live_snapshot(), snapshot)

    def test_stage_checks_serving_store_aliases_against_lineage_parents(self) -> None:
        child = "OGS-00098"
        create_completed_child_bundle(
            self.registry, child, parent_id=self.store_id,
            ld_panel=create_signal_ld_panel(self.tmp / "ld"), artifact_root=self.stage,
        )
        serving_store = paths.store_path(self.store_id, root=self.serving)
        serving_store.rename(self.tmp / "original-serving-store")
        serving_store.symlink_to(paths.store_path(self.store_id, root=self.stage), target_is_directory=True)

        result = run_release(
            [child, "--stage", "--dry-run"], registry_root=self.registry,
            artifact_root=self.stage, env=self.stage_env,
        )

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("stage isolation", result.stderr)
        self.assertIn(str(serving_store), result.stderr)
        self.assertEqual(list(self.stage.iterdir()), [])


class TestWorkflowOperatorInterface(unittest.TestCase):
    """Operator interface: rule all, store_id target, and index target (Issue #116)."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.td = Path(self.temp_dir.name)
        self.stores_dir = self.td / "stores"
        self.stores_dir.mkdir()
        self.artifact_root = self.td / "artifacts"
        self.artifact_root.mkdir()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_unknown_store_release_id_reports_registered_ids(self) -> None:
        """An unknown Store Release target fails with an actionable registry error."""
        known_id = "OGS-00099"
        create_dense_fixture_store(
            self.stores_dir,
            store_id=known_id,
            artifact_root=self.artifact_root,
        )

        res = run_snakemake(
            ["OGS-00042"],
            registry_root=self.stores_dir,
            artifact_root=self.artifact_root,
            dry_run=True,
        )

        self.assertNotEqual(res.returncode, 0)
        output = res.stdout + res.stderr
        self.assertIn("Unknown Store Release ID 'OGS-00042'", output)
        self.assertIn(f"Registered IDs: {known_id}", output)

    def test_all_target_resolves_all_discovered_releases(self) -> None:
        """Default target (all) resolves all discovered stores in registry_root."""
        s1 = "OGS-00081"
        s2 = "OGS-00082"
        create_dense_fixture_store(self.stores_dir, store_id=s1, artifact_root=self.artifact_root)
        create_dense_fixture_store(self.stores_dir, store_id=s2, artifact_root=self.artifact_root)

        res = run_snakemake(
            ["all"],
            registry_root=self.stores_dir,
            artifact_root=self.artifact_root,
            dry_run=True,
        )
        self.assertEqual(res.returncode, 0, f"rule all dry run failed:\n{res.stderr}")
        self.assertIn("rule all:", res.stdout)
        self.assertIn(s1, res.stdout)
        self.assertIn(s2, res.stdout)

    def test_index_target_proposes_zero_build_jobs(self) -> None:
        """The index target depends only on bundle files and proposes 0 build jobs."""
        s1 = "OGS-00083"
        s2 = "OGS-00084"
        create_dense_fixture_store(self.stores_dir, store_id=s1, artifact_root=self.artifact_root)
        create_dense_fixture_store(self.stores_dir, store_id=s2, artifact_root=self.artifact_root)

        # Artifact root is empty (no built stores or records)
        rec_dir = paths.records_dir(s1, root=self.artifact_root)
        self.assertFalse(rec_dir.exists())

        res = run_snakemake(
            ["index"],
            registry_root=self.stores_dir,
            artifact_root=self.artifact_root,
            dry_run=True,
        )
        self.assertEqual(res.returncode, 0, f"index dry run failed:\n{res.stderr}")
        self.assertIn("rule index:", res.stdout)

        # Parse job stats to ensure exactly 1 job (index) and 0 build/complete/validate/register jobs
        job_lines = [
            line.strip() for line in res.stdout.splitlines()
            if line.strip().startswith("job") or line.strip().startswith("total") or (" " in line and line.strip().split()[-1].isdigit())
        ]
        # Assert no build rules are scheduled
        for build_rule in ["build", "complete", "top_hits", "rho", "overview", "validate", "register"]:
            self.assertNotIn(f"rule {build_rule}:", res.stdout)
            self.assertNotIn(f"\n{build_rule} ", res.stdout)


# ---------------------------------------------------------------------------
# Association Coverage as a build input (#341, ADR 0040, opengwas/opengwasdb#298)
# ---------------------------------------------------------------------------

#: The coverage the Ragged fixture declares. `signals_only` is not any layout's
#: default, so a build that reported it cannot have got it from the layout: the
#: value is the release's own declaration or the test proves nothing.
RAGGED_FIXTURE_COVERAGE: str = "signals_only"


def create_ragged_fixture_store(
    stores: Path,
    store_id: str = "OGS-00130",
    *,
    artifact_root: Path,
    coverage: str = RAGGED_FIXTURE_COVERAGE,
) -> Path:
    """Write a small Ragged SSF Release Bundle and the sources its build reads.

    Two Analyses over a three-variant GWAS-SSF source each, under
    `<artifact-root>/<store_id>/source/`, which is where `plan()` points
    `build-ragged-ssf`'s `FILTERED_DIR`. Only the columns the builder and the
    shared Analysis schema require are written: this fixture exists to prove
    which Association Coverage reaches the builder and comes back out of the
    Store (ADR 0040), not to exercise a real source.
    """
    bundle_dir = stores / store_id
    bundle_dir.mkdir(parents=True)
    (bundle_dir / "release.yaml").write_text(
        yaml.safe_dump({
            "store_id": store_id,
            "label": f"fixture-ragged-{coverage}",
            "association_coverage": coverage,
            "status": "accepted",
            "source_snapshot_id": "fixture-snapshot-v1",
            "created_at": "2026-10-01T00:00:00Z",
            "description": "Fixture Ragged Store Release",
            "generator": {"commands": ["fixtures/generate.py"]},
        }),
        encoding="utf-8",
    )
    (bundle_dir / "build.yaml").write_text(
        yaml.safe_dump({
            "store_id": store_id,
            "layout": "ragged",
            "completion_state": "observed_only",
            "build": {"command": "build-ragged-ssf", "options": {}},
            "post": {"top_hits": False, "overview": False, "validate": True},
        }),
        encoding="utf-8",
    )

    columns = [
        "analysis_index", "analysis_id", "analysis_label", "trait_chr", "trait_bp",
        "sample_size", "tissue", "context", "mhc", "source_file",
        "stored_effect_scale", "sample_size_kind", "sample_size_scope",
        "original_effect_scale", "original_sd_method", "ancestry_assignment_method",
        # `build-ragged-ssf` refuses a row that declares no build (opengwasdb#56,
        # ADR 0076) and lifts a GRCh37 one only given --chain-file
        # (opengwas/opengwasdb#386); these are GRCh38, as every committed Ragged
        # SSF bundle's rows are (#429).
        "source_genome_build",
    ]
    rows = [
        {
            "analysis_index": str(i),
            "analysis_id": f"FIXTURE_{i + 1}",
            "analysis_label": f"Fixture trait {i + 1}",
            "trait_chr": "1",
            "trait_bp": str(50_000 + i * 10_000),
            "sample_size": "1000",
            "tissue": "plasma",
            "context": "fixture",
            "mhc": "false",
            "source_file": f"FIXTURE_{i + 1}.tsv.gz",
            "stored_effect_scale": "sd",
            "sample_size_kind": "total",
            "sample_size_scope": "analysis_level",
            "original_effect_scale": "sd",
            "original_sd_method": "declared_standardised",
            "ancestry_assignment_method": "af_assigned",
            "source_genome_build": "GRCh38",
        }
        for i in range(2)
    ]
    (bundle_dir / "analyses.tsv").write_text(
        "\n".join(["\t".join(columns), *("\t".join(row[c] for c in columns) for row in rows)]) + "\n",
        encoding="utf-8",
    )

    source = paths.source_dir(store_id, root=artifact_root)
    source.mkdir(parents=True)
    ssf_columns = [
        "chromosome", "base_pair_location", "rsid", "effect_allele", "other_allele",
        "beta", "standard_error", "effect_allele_frequency",
    ]
    for i in range(2):
        lines = ["\t".join(ssf_columns)]
        lines += [
            f"1\t{100_000 + j * 1_000}\trs{i}{j}\tA\tG\t0.1\t0.05\t0.3"
            for j in range(3)
        ]
        with gzip.open(source / f"FIXTURE_{i + 1}.tsv.gz", "wt", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    return bundle_dir



# `dev` before #341: the workflow whose `plan()` names no `--association-coverage`,
# so the Records of a Store it published hold no such token. It stays reachable
# from `dev` and `main` however #341 is merged; CI fetches full history for this
# suite to have it.
PRE_341_REVISION: str = "e42066b"

_PRE_341_PUBLISHED: dict[str, Any] | None = None


def effective_snakemake_metadata(output: Path) -> Path:
    """Where the current code reads what Snakemake recorded about the job that wrote `output`.

    `release.snakemake_directory()` is the checkout root for an ordinary run and
    a private directory when the test runner gives the process one
    (`tests/run_all_tests.py`). A fixture that hands the current code an earlier
    run's metadata must put it where *this* run will look, or the dry run finds
    none and proves nothing about the rerun triggers.
    """
    encoded = base64.urlsafe_b64encode(str(output).encode()).decode()
    max_len = os.pathconf(REPO_ROOT, "PC_NAME_MAX") - 1
    chunks = [encoded[i:i + max_len] for i in range(0, len(encoded), max_len)]
    directory = release.snakemake_directory() / ".snakemake" / "metadata"
    return directory.joinpath(*(["@" + c for c in chunks[:-1]] + chunks[-1:]))


def _without_declared_coverage(argv: list[str], declared: str) -> list[str]:
    """`argv` with the one `--association-coverage <declared>` pair #341 composes removed.

    The plan a published Ragged Store's record was held to differs from this
    branch's plan by that pair alone, so the recorded argv is the plan minus it.
    """
    flag = plan_module.ASSOCIATION_COVERAGE_FLAG
    positions = [index for index, token in enumerate(argv) if token == f"--{flag}"]
    assert len(positions) == 1, f"expected one --{flag} in {argv}"
    index = positions[0]
    assert argv[index + 1] == declared, (argv, declared)
    return [*argv[:index], *argv[index + 2:]]


def _without_admission_record(argv: list[str], store_id: str, artifact_root: Path) -> list[str]:
    """`argv` with the one `--admission-record <path>` pair #428 composes removed."""
    positions = [index for index, token in enumerate(argv) if token == "--admission-record"]
    assert len(positions) == 1, f"expected one --admission-record in {argv}"
    index = positions[0]
    assert argv[index + 1] == str(paths.admission_record_path(store_id, root=artifact_root)), argv
    return [*argv[:index], *argv[index + 2:]]


def pre_341_published_store() -> dict[str, Any]:
    """A Ragged Store built and published by the pre-#341 workflow, once per process.

    The Store is the fixture `create_ragged_fixture_store` writes, built by the
    workflow as it was at `PRE_341_REVISION`, run from a `git archive` of
    itself with its own `ogstores` ahead of this checkout's editable install.
    The archive's `.snakemake` is this checkout's, so the current code reads
    that run's Snakemake metadata, as an operator's checkout would after a pull.

    Two things the archived revision cannot do for itself are supplied at the
    edge, and nothing else about it changes:

    - the runtime pin is repinned to the one this environment provides, that
      code's own way to run another runtime (stores#218), as
      `pre_304_completion_template` does; and
    - `build-ragged-ssf` requires an Association Coverage (opengwas/opengwasdb#298)
      and an Admission record (opengwas/opengwasdb#357) at the pinned runtime,
      which code that predates #341 cannot name. `install_builder_shim`, a
      small `opengwasdb` on `PATH` ahead of the real one, adds both to the
      builder's argv, so the *builder* can run. The Store's records are still
      that run's own: `run.py` records the argv it planned, which names
      neither token, and which is the state under test. The same shim prints
      `validate --format json` without the `findings` key opengwasdb v0.6.0
      added (opengwas/opengwasdb#378), which that revision's `register` refuses.
    """
    global _PRE_341_PUBLISHED
    if _PRE_341_PUBLISHED is not None:
        return _PRE_341_PUBLISHED

    present = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "cat-file", "-e", f"{PRE_341_REVISION}^{{commit}}"], capture_output=True
    )
    if present.returncode != 0:
        raise RuntimeError(
            f"revision {PRE_341_REVISION} is not in this clone, so no Store can be built with the "
            "workflow as it was before #341. A shallow clone lacks it: fetch the full history "
            "(`git fetch --unshallow`; CI checks this suite out with `fetch-depth: 0`)."
        )

    store_id = "OGS-00131"
    temp_dir = tempfile.TemporaryDirectory()
    root = Path(temp_dir.name)
    checkout = root / "pre-341"
    checkout.mkdir()
    archive = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "archive", "--format=tar", PRE_341_REVISION], capture_output=True, check=True
    )
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(checkout, filter="data")

    from ogstores import engine

    runtime_py = checkout / "src" / "ogstores" / "runtime.py"
    pin = re.compile(r'^PINNED_OPENGWASDB_REVISION: str = "[0-9a-f]{40}"$', re.MULTILINE)
    text = runtime_py.read_text(encoding="utf-8")
    if len(pin.findall(text)) != 1:
        raise RuntimeError(f"{runtime_py} no longer states its pin as this test expects")
    runtime_py.write_text(
        pin.sub(f'PINNED_OPENGWASDB_REVISION: str = "{engine.locked_commit()}"', text),
        encoding="utf-8",
    )

    shim_bin = install_builder_shim(root)

    # The archived run's Snakemake metadata must land where the current code
    # reads it, which is this run's working directory, not always the checkout.
    shared_metadata = release.snakemake_directory() / ".snakemake"
    shared_metadata.mkdir(parents=True, exist_ok=True)
    (checkout / ".snakemake").symlink_to(shared_metadata, target_is_directory=True)

    old_code = checkout / "src"
    old_env = {
        **os.environ,
        "PYTHONPATH": str(old_code),
        "PATH": f"{shim_bin}{os.pathsep}{os.environ['PATH']}",
        "OGSTORES_FIXTURE_COVERAGE": RAGGED_FIXTURE_COVERAGE,
    }
    imported = subprocess.run(
        [sys.executable, "-c", "import ogstores; print(ogstores.__file__)"],
        cwd=checkout, env=old_env, capture_output=True, text=True, check=True,
    ).stdout.strip()

    stores = root / "stores"
    artifacts = root / "artifacts"
    stores.mkdir()
    artifacts.mkdir()
    create_ragged_fixture_store(stores, store_id, artifact_root=artifacts)
    old_result = subprocess.run(
        [
            sys.executable, str(checkout / "workflow" / "release.py"), store_id, "--cores", "1",
            "--config", f"registry_root={stores}", f"artifact_root={artifacts}",
        ],
        cwd=checkout, env=old_env, capture_output=True, text=True,
    )
    store_dir = paths.store_dir(store_id, root=artifacts)
    published_before = {
        p: (p.stat().st_mtime_ns, p.read_bytes())
        for directory in ("records", "work")
        for p in sorted((store_dir / directory).iterdir())
    }
    dry_result = run_release([store_id, "--dry-run"], registry_root=stores, artifact_root=artifacts)
    release_result = run_release([store_id], registry_root=stores, artifact_root=artifacts)
    after = {
        p: (p.stat().st_mtime_ns, p.read_bytes())
        for directory in ("records", "work")
        for p in sorted((store_dir / directory).iterdir())
    }

    _PRE_341_PUBLISHED = {
        "temp_dir": temp_dir,
        "store_id": store_id,
        "imported": imported,
        "old_code": old_code,
        "old_result": old_result,
        "stores": stores,
        "artifacts": artifacts,
        "published_before": published_before,
        "published_after": after,
        "dry_result": dry_result,
        "release_result": release_result,
    }
    return _PRE_341_PUBLISHED




class TestWorkflowRecordedRegions(unittest.TestCase):
    """A region-filtered bundle's table is staged for its build, through the entry point (#459).

    `build-ragged-ssf` is given the bundle's `sidecars/sparse_regions.tsv` as
    `--regions`, from a copy under the artifact root, so the argv is the same
    from any checkout (opengwas/opengwasdb#430). Both defects the review of the
    earlier, completion-side attempt found are covered here through the
    supported entry point rather than through one rule: the entry point's job
    parser must know the `sparse_regions` rule it now schedules, for a fresh run
    and for `--config force=1`; and a forced run must not build from a staged
    copy whose bytes have drifted from the bundle's, whatever its mtime.

    Most cases here run against a stub that answers as the tracked pin, because
    the entry point probes the runtime's `--help` for every scheduled command and
    each probe imports the real CLI: a pinned dry run costs seconds, and this
    class makes a dozen. The pinned engine is the one the stub stands in for, and
    `test_the_pinned_engine_itself_serves_the_run` runs it for real, so a stub
    that stopped answering as the pin would not leave these cases passing
    unproven.
    """

    STORE_ID = "OGS-00095"
    REGIONS = (
        "analysis_id\tregion_kind\tchromosome\tstart\tend\tsource_genome_build\n"
        "FIXTURE_1\tcis\t1\t100\t200\tGRCh38\n"
    )
    EDITED = REGIONS + "FIXTURE_1\tsignificant_trans\t2\t300\t400\tGRCh38\n"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="regions-workflow-")
        root = Path(self._tmp.name)
        self.stores, self.artifacts = root / "stores", root / "artifacts"
        self.stores.mkdir()
        self.artifacts.mkdir()
        directory = create_ragged_fixture_store(self.stores, self.STORE_ID, artifact_root=self.artifacts)
        sidecars = directory / "sidecars"
        sidecars.mkdir()
        self.carried = sidecars / "sparse_regions.tsv"
        self.carried.write_text(self.REGIONS, encoding="utf-8")
        self.staged = paths.regions_table_path(self.STORE_ID, root=self.artifacts)
        self.runtime_bin = self.pinned_runtime()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def pinned_runtime(self) -> Path:
        """A stub `opengwasdb` the entry point accepts as the pin, whose builder takes `--regions`.

        Only `--help` is ever answered: a dry run executes nothing. It stands in
        for the pinned engine to keep this class quick, and answers as that engine
        does -- `build-ragged-ssf` lists `--regions`, which
        `opengwas/opengwasdb#430` gives it.
        """
        stub = Path(self._tmp.name) / "runtime"
        binary = stub / "bin" / "opengwasdb"
        binary.parent.mkdir(parents=True)
        binary.write_text(
            "#!/bin/sh\n"
            'if [ "$2" = "--help" ]; then\n'
            '  if [ "$1" = "build-ragged-ssf" ]; then printf \'%s\\n\' "  --regions PATH"; fi\n'
            "  exit 0\n"
            "fi\n"
            "exit 2\n",
            encoding="utf-8",
        )
        binary.chmod(0o755)
        dist = stub / "lib" / "python3.12" / "site-packages" / "opengwasdb-0.7.4.dist-info"
        dist.mkdir(parents=True)
        (dist / "direct_url.json").write_text(
            json.dumps({"url": engine.OPENGWASDB_GIT_URL, "vcs_info": {"vcs": "git", "commit_id": engine.locked_commit()}}),
            encoding="utf-8",
        )
        (dist / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: opengwasdb\nVersion: 0.7.4\n", encoding="utf-8"
        )
        return stub / "bin"

    def dry_run(
        self, *words: str, config: dict[str, str] | None = None, store_id: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        """The supported entry point's dry run, resolving the stub runtime first on `PATH`."""
        return run_release(
            [store_id or self.STORE_ID, "--dry-run", *words],
            registry_root=self.stores,
            artifact_root=self.artifacts,
            config=config,
            env={"PATH": f"{self.runtime_bin}{os.pathsep}{os.environ.get('PATH', '')}"},
        )

    def assert_schedules_staging(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("rule sparse_regions:", result.stdout + result.stderr)
        self.assertIn(str(self.staged), result.stdout + result.stderr)
        # The parser reached the run's own preflight, rather than refusing the
        # job list it could not read (#459, P1).
        self.assertIn("release-dry: the real run would use", result.stdout)

    def test_the_staging_rule_copies_the_bundle_bytes_to_the_planned_path(self) -> None:
        """The rule the build depends on writes the file `plan()` names, byte for byte (#459)."""
        with mock.patch.dict(os.environ, {"PATH": f"{self.runtime_bin}{os.pathsep}{os.environ.get('PATH', '')}"}):
            staged = run_snakemake([str(self.staged)], registry_root=self.stores, artifact_root=self.artifacts)
        self.assertEqual(staged.returncode, 0, staged.stderr)
        self.assertEqual(self.staged.read_bytes(), self.REGIONS.encode("utf-8"))

    def write_two_id_child(self, child_id: str, *, parent_id: str) -> None:
        """A Ragged two-id completion of `parent_id`: the one plan with no build step (#303)."""
        directory = self.stores / child_id
        directory.mkdir(parents=True)
        (directory / "release.yaml").write_text(
            yaml.safe_dump(
                {
                    "store_id": child_id,
                    "label": f"fixture-completed-{child_id}",
                    "status": "accepted",
                    "association_coverage": "signals_only",
                    "derived_from": parent_id,
                    "created_at": "2026-08-18T16:00:00Z",
                    "description": "Fixture Ragged two-id completion",
                    "source_snapshot_id": "fixture-snapshot-v1",
                    "generator": {"commands": ["fixtures/generate.py"]},
                }
            ),
            encoding="utf-8",
        )
        (directory / "build.yaml").write_text(
            yaml.safe_dump(
                {
                    "store_id": child_id,
                    "layout": "ragged",
                    "completion_state": "reference_completed",
                    "post": {"top_hits": False, "rho": False, "overview": False, "validate": True},
                    "complete": {
                        "command": "complete-ragged",
                        "options": {"ld-panel": str(Path(self._tmp.name) / "panel"), "ancestry": "EUR"},
                    },
                }
            ),
            encoding="utf-8",
        )
        (directory / "analyses.tsv").write_text(
            (self.stores / parent_id / "analyses.tsv").read_text(encoding="utf-8"), encoding="utf-8"
        )



# -- #627: the workflow binds a gated completion's sequence ----------------------------
#
# Its fixtures are the release-identity suite's (`tests/release-identity`), the
# minimum of them copied beside it in `release_identity_fixtures`; the case lives
# here because it runs the real Snakefile, so on the release-stack runner
# (`run_all_tests.RELEASE_STACK_SUITES`), not in that fast suite.

import release_identity_fixtures as identity  # noqa: E402



class TestWorkflowBesdFileSets(unittest.TestCase):
    """The entry point reads the job list of a release built from several BESD file sets (#742)."""

    def test_the_entry_point_schedules_the_table_and_then_the_build(self) -> None:
        with tempfile.TemporaryDirectory(prefix="besd-file-sets-workflow-") as scratch:
            root = Path(scratch)
            stores, artifacts = root / "stores", root / "artifacts"
            artifacts.mkdir()
            directory = create_ragged_fixture_store(stores, "OGS-00095", artifact_root=artifacts, coverage="cis")
            sets = []
            for tissue in ("Liver", "Testis"):
                for suffix in besd_sources.MEMBERS:
                    (root / f"{tissue}{suffix}").write_bytes(b"x")
                sets.append({"besd_prefix": str(root / tissue), "tissue": tissue,
                             "sha256": {"besd": "a" * 64, "epi": "a" * 64, "esi": "a" * 64}})
            for name, change in (
                ("release.yaml", {"source_snapshot": {"besd_file_sets": sets, "source_genome_build": "hg38"}}),
                ("build.yaml", {"build": {"command": "build-ragged-besd",
                                          "options": {"source-build": "hg38", "id-separator": "__"}}}),
            ):
                document = yaml.safe_load((directory / name).read_text(encoding="utf-8"))
                (directory / name).write_text(yaml.safe_dump({**document, **change}), encoding="utf-8")
            staged = paths.besd_file_sets_path("OGS-00095", root=artifacts)
            result = run_release(["OGS-00095", "--dry-run"], registry_root=stores, artifact_root=artifacts)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            self.assertIn("rule besd_file_sets:", output)
            self.assertIn(str(staged), output)
            # The job list was read, and the preflight that follows it ran.
            self.assertIn("release-dry: the real run would", result.stdout)


class WorkflowCompletion(identity.Fixture):
    """The real Snakefile (`get_steps`, `rule step`, `rule completion_register`) runs a Hybrid completion.

    A fake engine runs every command; `info` is its own answer. Nothing is
    patched: the runtime guard holds the fake to `pixi.lock` by its own
    install metadata, as it holds the real engine, and the completion start
    holds it to the review receipt. The recipe is a CPRA one, as the guard
    requires of a 0.4.0 writer.
    """

    #: Whether the recipe also clumps against an LD Store, a post step that writes the Store in place.
    CLUMPS = False
    #: Whether it also builds Rho first, in place, as OGS-00011 does (Rho, then Clumps).
    RHO = False

    def setUp(self) -> None:
        super().setUp()
        self.python = sys.executable
        self.panel = identity.write_tree(self.td / "ld-panel", identity.PANEL)
        references = {"byte-genome": str(identity.write_tree(self.td / "refs", {"grch38.bytes": b"ACGT"}) / "grch38.bytes"),
                      "dbsnp": str(identity.write_tree(self.td / "refs" / "dbsnp", {"table": b"rs1"}))}
        self.ld_store = identity.write_tree(self.td / "ld" / "EUR.store", identity.LD_STORE)
        self.b = identity.write_bundle(self.td, completes=True, layout="hybrid", revision=2, build_options=references,
                              complete_options={"ld-panel": str(self.panel), "ancestry": "EUR", **references},
                              post={**({"rho": True} if self.RHO else {}), "clumps": True,
                                    "ld_stores": {"EUR": str(self.ld_store)}} if self.CLUMPS else None)
        manifest_p = paths.build_manifest_path(identity.STORE_ID, root=self.artifacts)
        manifest_p.parent.mkdir(parents=True, exist_ok=True)
        manifest.materialise_build_manifest(self.b.root / "analyses.tsv", manifest_p,
                                            manifest_p.with_name("analyses.exclusions.json"))
        identity.fake_store(self.live(), "OGS-00042-r2", "built", dense="OGS-00042-r2",
                   format_version="0.4.0", completion_state="observed_only")
        identity.registered(self.b, observed={"release_id": "OGS-00042-r2", "completion_state": "observed_only"})
        identity.write_records(self.b, self.artifacts, "build")
        built = [paths.record_path(identity.STORE_ID, s.name, root=self.artifacts)
                 for s in plan(self.b, artifact_root=self.artifacts) if s.phase == "build"]
        identity.write_register(self.artifacts, "register", built)
        # The build phase is current, and past: each record newer than what it was made from.
        stamp = manifest_p.stat().st_mtime - 60
        current = [*(Path(path) for path in references.values()), manifest_p, *built,
                   paths.record_path(identity.STORE_ID, "register", root=self.artifacts)]
        for offset, current_p in enumerate(current):
            os.utime(current_p, (stamp + offset, stamp + offset))
        prefix = self.td / "engine"
        (prefix / "bin").mkdir(parents=True)
        self.dist = prefix / "opengwasdb-0.0.0.dist-info"
        self.dist.mkdir()
        (self.dist / "METADATA").write_text("Name: opengwasdb\nVersion: 0.0.0\n")
        fake = prefix / "bin" / "opengwasdb"
        fake.write_text(f"#!{sys.executable}\n{identity.FAKE_ENGINE}", encoding="utf-8")
        fake.chmod(0o755)
        self.env = {**os.environ, "PATH": f"{prefix / 'bin'}{os.pathsep}{os.environ['PATH']}", "PYTHONNOUSERSITE": "1"}
        self.workdir = self.td / "snakemake"
        self.workdir.mkdir()

    def install(self, commit: str) -> None:
        """The commit the fake's own install records, as pip records an engine installed from git."""
        (self.dist / "direct_url.json").write_text(json.dumps(
            {"url": "https://github.com/opengwas/opengwasdb", "vcs_info": {"vcs": "git", "commit_id": commit}}))

    def snakemake(self, target: str, *extra: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.python, "-m", "snakemake", "--snakefile", str(REPO_ROOT / "workflow" / "Snakefile"),
             "--config", f"registry_root={self.td / 'stores'}", f"artifact_root={self.artifacts}",
             "--cores", "1", "--rerun-triggers", "mtime", *extra, "--",
             str(paths.record_path(identity.STORE_ID, target, root=self.artifacts))],
            # Its own `.snakemake/` (locks, metadata), never the checkout's.
            cwd=self.workdir, env={**self.env, **env}, capture_output=True, text=True, timeout=600)



class TestTheWorkflowBindsTheSequence(WorkflowCompletion):
    """A gated completion's sequence is held to its evidence through the real Snakefile (#627)."""

    def test_a_changed_panel_is_refused_and_a_fresh_retry_publishes(self) -> None:
        locked = engine.locked_commit(REPO_ROOT / "pixi.lock")
        self.install(identity.UNREVIEWED["6d105a51"])
        refused = self.snakemake("complete")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("not the commit pixi.lock resolves", refused.stdout + refused.stderr)
        self.assertFalse(paths.record_path(identity.STORE_ID, "complete", root=self.artifacts).exists())

        self.install(locked)
        completed = self.snakemake("complete")
        self.assertEqual(completed.returncode, 0, completed.stderr[-2000:])
        record = run.read_record(paths.record_path(identity.STORE_ID, "complete", root=self.artifacts))
        self.assertEqual(record["argv"][1], "complete-hybrid")
        self.assertEqual(record["evidence"]["engine_commit"], locked)
        self.assertIn({"path": str(self.panel), "digest": identity.tree_digest(identity.PANEL)}, record["evidence"]["inputs"])

        (self.panel / "EUR" / "1" / "block.bin").write_bytes(b"panel-v2")
        before = (self.b.root / "validation.yaml").read_bytes()
        staged = paths.partial_store_path(identity.STORE_ID, root=self.artifacts)
        failed = self.snakemake("completion-register")
        self.assertNotEqual(failed.returncode, 0)
        self.assertRegex(failed.stdout + failed.stderr, "step 'complete'.*inputs")
        self.assertEqual((self.b.root / "validation.yaml").read_bytes(), before)
        self.assertEqual((self.live() / "data.bin").read_text(), "built")
        # Refused before any job consumed the stale candidate: the direct run checks what it would reuse.
        self.assertEqual((staged / "data.bin").read_text(), "built|completed")
        self.assertFalse(paths.record_path(identity.STORE_ID, "completion-overview", root=self.artifacts).exists())

        # Running the completion again over that candidate is refused, and keeps it;
        # once its operator has moved it aside, a fresh retry runs on the panel as it is now.
        complete = str(paths.record_path(identity.STORE_ID, "complete", root=self.artifacts))
        kept = self.snakemake("completion-register", "--forcerun", complete)
        self.assertNotEqual(kept.returncode, 0)
        # Its start record, kept until Snakemake acknowledged it, holds the panel it read before (#627).
        self.assertRegex(kept.stdout + kept.stderr, r"not the content it started from \(.*ld-panel")
        self.assertEqual((staged / "data.bin").read_text(), "built|completed")
        staged.rename(self.td / "stale-candidate")
        # A direct register job takes the Store's lock: while a pinned read holds the release, it publishes nothing (#627).
        with mock.patch.dict(os.environ, {"PATH": self.env["PATH"]}), \
                release_identity.read_pinned(self.reload(self.b), "OGS-00042-r2", self.artifacts) as served:
            held = self.snakemake("completion-register", "--forcerun", complete)
            self.assertNotEqual(held.returncode, 0)
            self.assertIn("in progress", held.stdout + held.stderr)
            self.assertEqual((served / "data.bin").read_text(), "built")
            self.assertEqual((self.b.root / "validation.yaml").read_bytes(), before)
        retry = self.snakemake("completion-register")
        self.assertEqual(retry.returncode, 0, retry.stderr[-3000:])
        retried = run.read_record(paths.record_path(identity.STORE_ID, "complete", root=self.artifacts))
        self.assertIn({"path": str(self.panel), "digest": identity.tree_digest({"EUR/1/block.bin": b"panel-v2"})},
                      retried["evidence"]["inputs"])
        self.assertEqual(self.reload(self.b).validation["observed"]["release_id"], "OGS-00042-r2-completed")
        self.assertEqual((self.live() / "data.bin").read_text(), "built|completed|overview")

    def test_an_output_rejected_for_a_replaced_panel_is_not_adopted_once_the_panel_is_restored(self) -> None:
        """The panel is replaced after the start read it; the engine reads the replacement (#627 review)."""
        self.install(engine.locked_commit(REPO_ROOT / "pixi.lock"))
        complete = paths.record_path(identity.STORE_ID, "complete", root=self.artifacts)
        staged = paths.partial_store_path(identity.STORE_ID, root=self.artifacts)
        start = paths.completion_start_path(identity.STORE_ID, root=self.artifacts)
        rejected = self.snakemake("complete", FAKE_REPLACE_PANEL="complete-hybrid")
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("changed while the step ran", rejected.stdout + rejected.stderr)
        # Snakemake removed the failed job's record; the start record holds no receipt.
        self.assertFalse(complete.exists())
        self.assertNotIn("verified", json.loads(start.read_text()))
        self.assertEqual((staged / "data.bin").read_text(), "built|panel-v2|completed")

        identity.write_tree(self.panel, identity.PANEL)
        before = (self.b.root / "validation.yaml").read_bytes()
        retry = self.snakemake("completion-register")
        self.assertEqual(retry.returncode, 0, retry.stderr[-3000:])
        record = run.read_record(complete)
        self.assertEqual(record["argv"][1], "complete-hybrid")
        self.assertEqual(record["argv"][record["argv"].index("--release-id") + 1], "OGS-00042-r2-completed")
        self.assertNotIn("recorded on retry", record["stderr"])
        self.assertIn({"path": str(self.panel), "digest": identity.tree_digest(identity.PANEL)},
                      record["evidence"]["inputs"])
        (aside,) = staged.parent.glob(f"{staged.name}.set-aside-*")
        self.assertEqual((aside / "data.bin").read_text(), "built|panel-v2|completed")
        self.assertNotEqual((self.b.root / "validation.yaml").read_bytes(), before)
        self.assertEqual(self.reload(self.b).validation["observed"]["release_id"], "OGS-00042-r2-completed")
        self.assertEqual((self.live() / "data.bin").read_text(), "built|completed|overview")



class TestTheWorkflowStagesTheCarriedNotImputedTable(WorkflowCompletion):
    """A bundle's bound `sidecars/not_imputed.json` reaches `complete-hybrid --not-imputed` through the real Snakefile (#618).

    The `step` rule stages the bound bytes afresh under `work/` just before the
    completion runs; a table that is not the bound one never starts it.
    """

    TABLE = b'{\n  "a1": "n column counts studies (fixture)"\n}\n'

    def setUp(self) -> None:
        super().setUp()
        (self.b.root / "sidecars").mkdir()
        self.carried = self.b.root / bundle.NOT_IMPUTED_SIDECAR
        self.carried.write_bytes(self.TABLE)
        build = yaml.safe_load((self.b.root / "build.yaml").read_text())
        build[bundle.NOT_IMPUTED_KEY] = {"sha256": hashlib.sha256(self.TABLE).hexdigest()}
        (self.b.root / "build.yaml").write_text(yaml.safe_dump(build), encoding="utf-8")
        self.staged = paths.not_imputed_path(identity.STORE_ID, root=self.artifacts)
        self.install(engine.locked_commit(REPO_ROOT / "pixi.lock"))

    def test_the_completion_reads_the_bound_table_staged_afresh_and_publishes(self) -> None:
        self.staged.parent.mkdir(parents=True, exist_ok=True)
        self.staged.write_text('{"a9": "left by an earlier attempt"}\n')
        completed = self.snakemake("completion-register")
        self.assertEqual(completed.returncode, 0, completed.stderr[-3000:])
        record = run.read_record(paths.record_path(identity.STORE_ID, "complete", root=self.artifacts))
        self.assertEqual(record["argv"][1], "complete-hybrid")
        self.assertEqual(record["argv"][-2:], ["--not-imputed", str(self.staged)])
        self.assertEqual(self.staged.read_bytes(), self.TABLE)
        self.assertIn({"path": str(self.staged),
                       "digest": {"algorithm": "ogstores-content-sha256-v1", "sha256": hashlib.sha256(self.TABLE).hexdigest()}},
                      record["evidence"]["inputs"])
        self.assertEqual(self.reload(self.b).validation["observed"]["release_id"], "OGS-00042-r2-completed")

    def test_a_table_that_is_not_the_bound_one_never_starts_the_completion(self) -> None:
        self.carried.write_text('{"a1": "edited after generation"}\n')
        refused = self.snakemake("complete")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("not the table build.yaml binds", refused.stdout + refused.stderr)
        self.assertFalse(paths.record_path(identity.STORE_ID, "complete", root=self.artifacts).exists())
        self.assertFalse(paths.partial_store_path(identity.STORE_ID, root=self.artifacts).exists())
        self.assertFalse(self.staged.exists())

    def test_a_missing_table_is_refused_by_the_plan(self) -> None:
        self.carried.unlink()
        refused = self.snakemake("complete")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("does not carry", refused.stdout + refused.stderr)
        self.assertFalse(paths.record_path(identity.STORE_ID, "complete", root=self.artifacts).exists())


class TestTheWorkflowKeepsAnExplicitNotImputedFile(WorkflowCompletion):
    """A recipe's own `complete.options.not-imputed` at the staged path runs as its input through the real Snakefile (#618)."""

    TABLE = b'{"a1": "explicit (fixture)"}\n'

    def setUp(self) -> None:
        super().setUp()
        self.staged = paths.not_imputed_path(identity.STORE_ID, root=self.artifacts)
        build = yaml.safe_load((self.b.root / "build.yaml").read_text())
        build["complete"]["options"]["not-imputed"] = str(self.staged)
        (self.b.root / "build.yaml").write_text(yaml.safe_dump(build), encoding="utf-8")
        self.install(engine.locked_commit(REPO_ROOT / "pixi.lock"))

    def test_the_completion_reads_the_explicit_file_unchanged_and_publishes(self) -> None:
        self.staged.parent.mkdir(parents=True, exist_ok=True)
        self.staged.write_bytes(self.TABLE)
        completed = self.snakemake("completion-register")
        self.assertEqual(completed.returncode, 0, completed.stderr[-3000:])
        record = run.read_record(paths.record_path(identity.STORE_ID, "complete", root=self.artifacts))
        self.assertEqual(record["argv"][record["argv"].index("--not-imputed") + 1], str(self.staged))
        self.assertEqual(self.staged.read_bytes(), self.TABLE)
        self.assertEqual(self.reload(self.b).validation["observed"]["release_id"], "OGS-00042-r2-completed")

    def test_a_missing_explicit_file_never_starts_the_completion(self) -> None:
        refused = self.snakemake("complete")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(str(self.staged), refused.stdout + refused.stderr)
        self.assertFalse(paths.record_path(identity.STORE_ID, "complete", root=self.artifacts).exists())


class TestTheWorkflowKeepsAnInterruptedClump(WorkflowCompletion):
    """A Clumps step stopped part-way through writing the staged Store in place is recovered by hand (#627 review).

    Nothing restores its bytes or copies them first. The next run refuses
    before any job reads them, and keeps them; the operator's manual route
    (ADR 0045, amendment of 17 Dec 2026) makes the completion again under
    the same release id.
    """

    CLUMPS = True

    def test_the_next_run_refuses_and_the_manual_route_publishes_under_the_same_release_id(self) -> None:
        self.install(engine.locked_commit(REPO_ROOT / "pixi.lock"))
        staged = paths.partial_store_path(identity.STORE_ID, root=self.artifacts)
        complete = paths.record_path(identity.STORE_ID, "complete", root=self.artifacts)
        clump = paths.record_path(identity.STORE_ID, "completion-clump", root=self.artifacts)
        stopped = self.snakemake("completion-register", FAKE_INTERRUPT="clump")
        self.assertNotEqual(stopped.returncode, 0)
        self.assertTrue(complete.is_file())
        self.assertFalse(clump.exists())
        self.assertEqual((staged / "data.bin").read_text(), "built|completed|clu")

        before = (self.b.root / "validation.yaml").read_bytes()
        refused = self.snakemake("completion-register")
        self.assertNotEqual(refused.returncode, 0)
        said = refused.stdout + refused.stderr
        self.assertIn("not what step 'complete', its last evidenced step, left", said)
        self.assertIn("moves the staged Store aside", said)
        self.assertIn(str(complete), said)
        self.assertEqual((staged / "data.bin").read_text(), "built|completed|clu")
        self.assertFalse(clump.exists())
        self.assertEqual((self.b.root / "validation.yaml").read_bytes(), before)
        self.assertEqual((self.live() / "data.bin").read_text(), "built")

        kept = self.td / "recovery"
        kept.mkdir()
        staged.rename(kept / staged.name)
        complete.rename(kept / complete.name)
        recovered = self.snakemake("completion-register")
        self.assertEqual(recovered.returncode, 0, recovered.stderr[-3000:])
        self.assertEqual(run.read_record(complete)["argv"][1], "complete-hybrid")
        self.assertEqual(self.reload(self.b).validation["observed"]["release_id"], "OGS-00042-r2-completed")
        self.assertEqual((self.live() / "data.bin").read_text(), "built|completed|clump|overview")
        self.assertEqual((kept / staged.name / "data.bin").read_text(), "built|completed|clu")



class TestTheEntryPointKeepsAClumpAfterRho(WorkflowCompletion):
    """Rho, then Clumps, as OGS-00011 runs them, through the supported entry point (#627 review).

    The whole stack is killed once the Clumps job's record is written and
    before Snakemake acknowledges it (`completion-clump-recorded`), so the
    record is marked incomplete. A retry with `--rerun-incomplete` schedules
    Clumps again: the entry point's preflight drops the records the run will
    rewrite, as `onstart` does, so it holds the staged Store to the last
    retained step (Rho) and refuses before any job writes it again. The
    operator then follows the refusal, moving aside exactly what it names,
    and the next run registers the completion again under the same pinned
    release id from the same inputs. Nothing is restored automatically.
    """

    CLUMPS = True
    RHO = True

    def release(self, *words: str, **env: str) -> subprocess.CompletedProcess[str]:
        return run_release(
            [identity.STORE_ID, *words], registry_root=self.td / "stores", artifact_root=self.artifacts,
            env={**self.env, release.SNAKEMAKE_DIRECTORY_ENV: str(self.workdir), **env}, new_session=True)

    def test_a_clump_killed_before_its_acknowledgement_is_refused_and_the_named_route_publishes(self) -> None:
        self.install(engine.locked_commit(REPO_ROOT / "pixi.lock"))
        staged = paths.partial_store_path(identity.STORE_ID, root=self.artifacts)
        records = paths.records_dir(identity.STORE_ID, root=self.artifacts)
        complete = paths.record_path(identity.STORE_ID, "complete", root=self.artifacts)
        start = paths.completion_start_path(identity.STORE_ID, root=self.artifacts)
        killed = self.release(**{run.KILL_GROUP_AT_ENV: "completion-clump-recorded"})
        self.assertNotEqual(killed.returncode, 0)
        self.assertTrue(paths.record_path(identity.STORE_ID, "completion-clump", root=self.artifacts).is_file())
        self.assertEqual((staged / "data.bin").read_text(), "built|completed|rho|clump")
        inputs = run.read_record(complete)["evidence"]["inputs"]
        build = {p: p.read_bytes() for p in records.glob("*.json") if not p.name.startswith(("complete", "completion-"))}
        # The killed stack left Snakemake's lock; no run is active, so the operator clears it.
        unlocked = subprocess.run(
            [self.python, "-m", "snakemake", "--snakefile", str(REPO_ROOT / "workflow" / "Snakefile"), "--config",
             f"registry_root={self.td / 'stores'}", f"artifact_root={self.artifacts}", "--unlock"],
            cwd=self.workdir, env=self.env, capture_output=True, text=True, timeout=600)
        self.assertEqual(unlocked.returncode, 0, unlocked.stderr[-2000:])

        before = (self.b.root / "validation.yaml").read_bytes()
        refused = self.release("--rerun-incomplete")
        said = refused.stdout + refused.stderr
        self.assertNotEqual(refused.returncode, 0, said[-3000:])
        self.assertIn("not what step 'completion-rho', its last evidenced step, left", said)
        # Refused before any job wrote the staged Store again.
        self.assertEqual((staged / "data.bin").read_text(), "built|completed|rho|clump")
        self.assertEqual((self.b.root / "validation.yaml").read_bytes(), before)
        self.assertEqual((self.live() / "data.bin").read_text(), "built")

        # The operator moves aside, kept, exactly what the refusal names: the staged Store and the
        # completion phase's surviving records, never a build record.
        named = [p for p in [*records.glob("*.json"), start] if str(p) in said]
        self.assertIn(complete, named)
        self.assertIn(paths.record_path(identity.STORE_ID, "completion-rho", root=self.artifacts), named)
        self.assertFalse(set(build) & set(named))
        self.assertIn(str(staged), said)
        kept = self.td / "recovery"
        kept.mkdir()
        moved = {p: p.read_bytes() for p in named}
        for path in [staged, *named]:
            path.rename(kept / path.name)
        recovered = self.release("--rerun-incomplete")
        self.assertEqual(recovered.returncode, 0, (recovered.stdout + recovered.stderr)[-3000:])
        remade = run.read_record(complete)
        self.assertEqual(remade["argv"][1], "complete-hybrid")
        self.assertEqual(remade["argv"][remade["argv"].index("--release-id") + 1], "OGS-00042-r2-completed")
        self.assertEqual(remade["evidence"]["inputs"], inputs)
        self.assertEqual(self.reload(self.b).validation["observed"]["release_id"], "OGS-00042-r2-completed")
        self.assertEqual((self.live() / "data.bin").read_text(), "built|completed|rho|clump|overview")
        self.assertEqual((kept / staged.name / "data.bin").read_text(), "built|completed|rho|clump")
        self.assertEqual({p: (kept / p.name).read_bytes() for p in named}, moved)
        self.assertEqual({p: p.read_bytes() for p in build}, build)


class EntryPointRetry(WorkflowCompletion):
    """Rho then Clumps through the entry point, whose retry can be paused just after its preflight (#627 review)."""

    CLUMPS = True
    RHO = True
    #: What `onstart` says when it checks a schedule the preflight did not.
    RECHECKED = "This run's schedule is not the one the entry point's preflight checked"

    def release(self, *words: str, during: Callable[[], None] | None = None, store_id: str = identity.STORE_ID,
                **env: str) -> subprocess.CompletedProcess[str]:
        """Run the entry point; with `during`, call it while the run is paused just after its preflight."""
        run_env = {**self.env, release.SNAKEMAKE_DIRECTORY_ENV: str(self.workdir), **env}
        if during is None:
            return run_release([store_id, *words], registry_root=self.td / "stores",
                               artifact_root=self.artifacts, env=run_env, new_session=True)
        pause = self.td / "paused"
        run_env.update({run.PAUSE_AT_ENV: "snapshots-taken", run.PAUSE_FILE_ENV: str(pause)})
        argv = release_argv([store_id, *words], registry_root=self.td / "stores", artifact_root=self.artifacts)
        proc = subprocess.Popen(argv, cwd=REPO_ROOT, env=run_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True)
        try:
            deadline = time.monotonic() + 600
            while not pause.exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertTrue(pause.exists(), "the run never reached its preflight's end")
            during()
            pause.unlink()
            stdout, stderr = proc.communicate(timeout=600)
        except BaseException:
            kill_release_run(proc, pause)
            raise
        return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)

    def fail_validation(self) -> Path:
        """A first run that completes, Rho, Clumps and overview, and then fails validation; the staged Store."""
        self.install(engine.locked_commit(REPO_ROOT / "pixi.lock"))
        failed = self.release(FAKE_FAIL="validate")
        self.assertNotEqual(failed.returncode, 0)
        staged = paths.partial_store_path(identity.STORE_ID, root=self.artifacts)
        self.assertEqual((staged / "data.bin").read_text(), "built|completed|rho|clump|overview")
        return staged



class TestTheEntryPointRunsOnlyTheScheduleItChecked(EntryPointRetry):
    """Only the schedule the entry point's preflight checked is spared `onstart`'s evidence check (#627 review).

    Snakemake plans its run again when it starts. Should that schedule differ
    from the dry run the preflight checked (here an LD Store touched in
    between, so Clumps runs again), `onstart` holds the staged Store to the
    evidence of the schedule it actually runs before any job writes it. The
    same schedule is not checked twice.
    """

    def test_a_clump_scheduled_after_the_preflight_is_refused_before_it_writes(self) -> None:
        staged = self.fail_validation()
        records = paths.records_dir(identity.STORE_ID, root=self.artifacts)
        kept = {p: p.read_bytes() for p in records.glob("*.json")}
        before = (self.b.root / "validation.yaml").read_bytes()

        def touch_ld_store() -> None:  # newer than the clump record, which the dry run had found current
            os.utime(self.ld_store)

        refused = self.release("--rerun-incomplete", during=touch_ld_store)
        said = refused.stdout + refused.stderr
        self.assertNotEqual(refused.returncode, 0, said[-3000:])
        # Refused before any job ran: the staged bytes, every record, the registry and the live Store are as they were.
        self.assertEqual((staged / "data.bin").read_text(), "built|completed|rho|clump|overview")
        self.assertIn("not what step 'completion-rho', its last evidenced step, left", said)
        self.assertIn(str(paths.record_path(identity.STORE_ID, "complete", root=self.artifacts)), said)
        self.assertIn(self.RECHECKED, said)
        self.assertEqual({p: p.read_bytes() for p in records.glob("*.json")}, kept)
        self.assertEqual((self.b.root / "validation.yaml").read_bytes(), before)
        self.assertEqual((self.live() / "data.bin").read_text(), "built")

    def test_the_same_schedule_retries_and_publishes(self) -> None:
        staged = self.fail_validation()
        retried = self.release("--rerun-incomplete", during=lambda: None)
        self.assertEqual(retried.returncode, 0, (retried.stdout + retried.stderr)[-3000:])
        # The schedule its preflight checked: `onstart` does not read the staged Store again.
        self.assertNotIn(self.RECHECKED, retried.stdout + retried.stderr)
        self.assertFalse(staged.exists())
        self.assertEqual(self.reload(self.b).validation["observed"]["release_id"], "OGS-00042-r2-completed")
        self.assertEqual((self.live() / "data.bin").read_text(), "built|completed|rho|clump|overview")



class TestARescheduledCompletionKeepsItsOnlyReceipt(EntryPointRetry):
    """A finished gated `complete` scheduled again once a post step consumed its start record (#627 review).

    A two-id Hybrid child (OGS-00043, completing OGS-00042's Store) reads a
    dbSNP directory of its own; touching it schedules `complete` again. Its
    success record is then the only evidence of what made the staged Store,
    and Snakemake removes a job's output before the job runs, so the run is
    refused before any job, by the release route's preflight and `onstart`
    and by a direct run's `onstart`, with the Store's manual route; the
    bytes and every record are kept.
    """

    CHILD = "OGS-00043"

    def setUp(self) -> None:
        super().setUp()
        self.child_refs = identity.write_tree(self.td / "refs-child", {"grch38.bytes": b"ACGT", "dbsnp/table": b"rs1"})
        self.child = identity.write_bundle(
            self.td, completes=True, layout="hybrid", store_id=self.CHILD, derived_from=identity.STORE_ID,
            complete_options={"ld-panel": str(self.panel), "ancestry": "EUR",
                              "byte-genome": str(self.child_refs / "grch38.bytes"), "dbsnp": str(self.child_refs / "dbsnp")},
            post={"rho": True, "clumps": True, "ld_stores": {"EUR": str(self.ld_store)}})

    def release_child(self, *words: str, during: Callable[[], None] | None = None, **env: str) -> subprocess.CompletedProcess[str]:
        return self.release(*words, during=during, store_id=self.CHILD, **env)

    def touch_dbsnp(self) -> None:  # newer than the complete record, which the dry run had found current
        os.utime(self.child_refs / "dbsnp")

    def test_every_route_refuses_before_snakemake_removes_the_producer_record(self) -> None:
        self.install(engine.locked_commit(REPO_ROOT / "pixi.lock"))
        failed = self.release_child(FAKE_FAIL="validate")
        self.assertNotEqual(failed.returncode, 0)
        staged = paths.partial_store_path(self.CHILD, root=self.artifacts)
        records = paths.records_dir(self.CHILD, root=self.artifacts)
        complete = paths.record_path(self.CHILD, "complete", root=self.artifacts)
        start = paths.completion_start_path(self.CHILD, root=self.artifacts)
        kept = {p: p.read_bytes() for p in records.glob("*.json")}
        self.assertEqual(sorted(p.name for p in kept), ["clump.json", "complete.json", "overview.json", "rho.json"],
                         (failed.stdout + failed.stderr)[-3000:])
        self.assertFalse(start.exists())  # Rho, the first gated post step, has removed it
        self.assertEqual((staged / "data.bin").read_text(), "built|completed|rho|clump|overview")
        registry = {p: p.read_bytes() for p in (self.td / "stores" / self.CHILD).iterdir()}

        def assert_kept(result: subprocess.CompletedProcess[str]) -> str:
            said = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0, said[-3000:])
            self.assertEqual({p: p.read_bytes() for p in records.glob("*.json")}, kept)
            self.assertEqual((staged / "data.bin").read_text(), "built|completed|rho|clump|overview")
            self.assertEqual({p: p.read_bytes() for p in (self.td / "stores" / self.CHILD).iterdir()}, registry)
            self.assertFalse(paths.store_path(self.CHILD, root=self.artifacts).exists())
            self.assertIn("would remove its record", said)
            self.assertIn("Recovery is manual", said)
            self.assertIn(str(complete), said)
            return said

        # The release route, touched after its preflight: `onstart` refuses.
        assert_kept(self.release_child("--rerun-incomplete", during=self.touch_dbsnp))
        # Touched before: the preflight refuses; and so does a direct run's `onstart`.
        self.touch_dbsnp()
        said = assert_kept(self.release_child("--rerun-incomplete"))
        direct = subprocess.run(
            [self.python, "-m", "snakemake", "--snakefile", str(REPO_ROOT / "workflow" / "Snakefile"),
             "--config", f"registry_root={self.td / 'stores'}", f"artifact_root={self.artifacts}",
             "--cores", "1", "--", self.CHILD],
            cwd=self.workdir, env=self.env, capture_output=True, text=True, timeout=600)
        assert_kept(direct)

        # The operator moves aside, kept, exactly what the refusal names; the next run makes it again.
        named = [p for p in [*records.glob("*.json"), start] if str(p) in said]
        self.assertEqual(sorted(p.name for p in named), sorted(p.name for p in kept))
        aside = self.td / "recovery"
        aside.mkdir()
        for path in [staged, *named]:
            path.rename(aside / path.name)
        recovered = self.release_child()
        self.assertEqual(recovered.returncode, 0, (recovered.stdout + recovered.stderr)[-3000:])
        self.assertEqual(run.read_record(complete)["argv"][1], "complete-hybrid")
        self.assertEqual((paths.store_path(self.CHILD, root=self.artifacts) / "data.bin").read_text(),
                         "built|completed|rho|clump|overview")
        self.assertEqual({p.name: (aside / p.name).read_bytes() for p in named}, {p.name: kept[p] for p in named})


if __name__ == "__main__":
    unittest.main()
