#!/usr/bin/env python3
"""Build the genome-wide AMR LD Reference Panel (#241), resumably, with receipts.

The owner approved this build on 2026-10-22 after the calibration pilot
(docs/amr-ld-pilot-evidence.md). It builds every block of the EUR layout
(``ld_regions_hg38.amr.tsv``) from the 345 1kGP Phase 3 AMR members of the
cached gnomAD v3.1.2 HGDP+1kGP callset, under the approved variant QC:
- PASS records only;
- at least 80% of members called;
- MAF >= 0.01 over called individuals;
- of the records sharing an ALID, the more frequent.

Stages, each a subprocess whose cost is recorded:
1. membership and preflight, as the pilot does;
2. conversion: each chromosome read once, PASS-only, with sites monomorphic in
   the members dropped (``--mac 1``), at most --readers chromosomes at a time;
3. construction: run_panels with the floor and the call-rate ceiling;
4. verification: verify_block for every built block, then
   find_underresolved_blocks at 0.9;
5. calibration: heldout_calibration on the pilot's five blocks;
6. the orientation gate: the finished panel's EAF is measured positively against
   the UKB ancestry mixture, and a panel that fails it is never reported
   completed (#348).

Every stage resumes, and each receipt is checked before it is trusted (#354).
Membership is frozen against the panel's own members/AMR.keep.sha256, from a
fresh copy in runs/<UTC>/members, so a changed sample list refuses the run
instead of finishing the panel under another membership. A converted
chromosome carries a JSON .complete marker naming its QC and members hash; one
recording a different conversion refuses rather than being reconverted.
run_panels skips valid blocks built under the same floor, a block already
verified clean since it was built is not verified again, and a calibration
result newer than its chromosome's conversion and recorded under the same
settings is reused. Each invocation writes
runs/<UTC>/receipt.json and runs/<UTC>/regions.tsv; summary.json covers the
whole declared panel, not only the chromosomes this invocation touched.

Run it under ``taskset`` with at most --cpus CPUs, and PYTHONNOUSERSITE=1.
"""
from __future__ import annotations

import argparse, csv, json, os, shutil, sys
from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from typing import TypeVar

import numpy as np

from acquire_hgdp1kgp import META, cohort_name
from ld_registry.conversion import sha256_of
from ld_registry.record import AUTOSOMES, NON_AUTOSOMES
from materialize_reference import (HAPLOID, MT_CALLS, MT_DENSE, NEEDS_SEX, VCF, convert_chromosome, convert_haploid,
                                  mt_calls_command)
from chromosomes import chromosome_rank
# sample_blocks: the one sampling policy the gate, the repair and this build
# share, imported so the identity is visible and testable here too (#348).
from verify_block import ANCESTRY_REFERENCE, ANCESTRY_GROUPS, gate_panel, sample_blocks  # noqa: F401
from run_amr_pilot import (AMR, HERE, PILOT, Steps, calibration_summary, directory_bytes, environment,
                           preflight_sources, read_ids, reconcile_membership, revision, utc)

T = TypeVar("T")
#: X, Y and MT's blocks (`make_non_autosomal_regions.py` writes them), beside the autosomal regions file.
NON_AUTOSOMAL = PILOT.parent / "ld_regions_non_autosomal_hg38.tsv"
#: The published sorted-form AMR panel's directory (hgdp1kgp-hg38-amr-ld, formerly OGL-00017), which a build must not write into.
PUBLISHED = Path("/data/opengwasdb/reference/hgdp1kgp-hg38-amr")
#: The AMR build's default chromosomes are the autosomes, as before: X, Y and MT are opt-in (`--chromosomes ... X Y MT`).
#: Y and MT are the engine's conversion (`opengwasdb ld convert`) of the frozen AMR keep, as for the other panels.
DEFAULT_CHROMOSOMES = list(AUTOSOMES)


def ordered_chromosomes(rows: Iterable[dict[str, str]]) -> list[str]:
    """The chromosomes the rows name, in the engine's order: 1-22, X, Y, MT."""
    return sorted({r["chr"] for r in rows}, key=chromosome_rank)


def block_label(row: dict[str, str]) -> str: return f"{row['chr']}_{row['start']}-{row['end']}"


def finish_panel(out: Path, args: argparse.Namespace, receipt: dict[str, object]) -> dict[str, object]:
    """The finished panel's orientation gate, recorded where a reader will look.

    It is the last thing that can refuse the run, and it takes its sample size
    from the same ``--orientation-blocks`` the construction gate does, so the two
    measure a panel the same way (#348).
    """
    orientation = gate_panel(out / "panel", "AMR", reference=args.ancestry_reference,
                             group=ANCESTRY_GROUPS["AMR"], blocks=args.orientation_blocks,
                             min_matches=args.min_orientation_matches)
    (out / "verify" / "orientation.json").parent.mkdir(parents=True, exist_ok=True)
    (out / "verify" / "orientation.json").write_text(json.dumps(orientation, indent=2, sort_keys=True) + "\n")
    receipt["orientation"] = orientation
    return orientation


# What a converted chromosome's .complete marker said before #354: PASS-only and
# MAC, nothing about which members. Markers are read, never rewritten, so it is
# still what the built panel carries.
LEGACY_MARKER = "plink2 PASS-only biallelic conversion of the AMR members; MAC >= 1"


def run_all(fn: Callable[[T], object], items: Iterable[T], workers: int) -> None:
    """Run ``fn`` over ``items`` on at most ``workers`` threads, all or nothing.

    Submissions stay at most ``workers`` deep, so the first exception -- a step's
    SystemExit, or Ctrl-C's KeyboardInterrupt -- cancels everything still queued
    and no further item starts. Items whose subprocess is already running finish
    before the exception leaves here: killing plink2 mid-chromosome would leave
    a half-written PGEN for the next run to trip over (#354).
    """
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending: set[Future[object]] = set()
        try:
            for item in items:
                pending.add(pool.submit(fn, item))
                if len(pending) < workers: continue
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in done: future.result()
            for future in pending: future.result()
        except BaseException:
            pool.shutdown(cancel_futures=True)
            raise


#: What each requested chromosome needs beside AMR.keep (ADR 0109): X the sex file and the males' keep (its count of
#: heterozygous male calls reads it), Y the sex file (the engine keeps the males). MT needs nothing beside the keep.
COMPANIONS = {"X": ("AMR.sex", "AMR.males.keep"), "Y": ("AMR.sex",)}


def companion_files(chromosomes: Iterable[str]) -> list[str]:
    return sorted({name for chrom in chromosomes for name in COMPANIONS.get(chrom, ())})


def freeze_membership(candidate_dir: Path, members_dir: Path, chromosomes: Iterable[str] = ()) -> str:
    """Freeze the membership this panel was started with; return its SHA-256.

    The files the requested ``chromosomes`` need beside AMR.keep (``COMPANIONS``) must exist, and are
    frozen the same way, each against its own ``<name>.sha256``: a missing one is refused here, not as a
    late plink2 error, and a changed one is refused as a changed keep is.

    make_membership writes a fresh copy into the run directory, so a rerun
    compares a candidate against members/ instead of against itself (#354). A
    first run has nothing to compare and adopts the candidate. A later run must
    match the frozen hash; a mismatch raises before anything is copied, because
    every converted chromosome and built block of this panel was made from the
    members/ bytes the panel was started with.
    """
    frozen = members_dir / "AMR.keep.sha256"
    candidate = sha256_of(candidate_dir / "AMR.keep")
    if frozen.exists() and frozen.read_text().strip() != candidate:
        raise SystemExit(f"AMR membership differs from the one this panel was started with "
                         f"({candidate} != {frozen.read_text().strip()})")
    companions = companion_files(chromosomes)
    pins = {"AMR.keep": candidate}
    for name in companions:
        if not (candidate_dir / name).exists():
            raise SystemExit(f"{name} is missing from {candidate_dir}: chromosomes {' '.join(chromosomes)} need it "
                             "(make_membership writes it from the cohort's sex column)")
        pinned = members_dir / f"{name}.sha256"
        pins[name] = sha256_of(candidate_dir / name)
        if pinned.exists() and pinned.read_text().strip() != pins[name]:
            raise SystemExit(f"{name} differs from the one this panel was started with")
    members_dir.mkdir(parents=True, exist_ok=True)
    for name in ("AMR.keep", "membership.json", *companions):
        source, target = candidate_dir / name, members_dir / name
        if source.exists() and (not target.exists() or source.read_bytes() != target.read_bytes()):
            shutil.copy(source, target)
    for name, digest in pins.items():
        pinned = members_dir / f"{name}.sha256"
        if not pinned.exists():
            pinned.write_text(digest + "\n")
    return candidate


def conversion_marker(pass_only: bool, mac: int | None, members_sha: str | None) -> str:
    """One JSON line naming exactly what a chromosome's conversion was given."""
    return json.dumps({"pass_only": pass_only, "mac": mac, "members_sha256": members_sha}, sort_keys=True) + "\n"


def marker_matches(text: str, expected: str) -> bool:
    """Whether a .complete marker's text records the conversion ``expected`` describes.

    The legacy marker names PASS-only and MAC and nothing else, so it matches a
    PASS-only MAC >= 1 conversion whatever members hash that one carries:
    membership is frozen separately, against the panel's own members/AMR.keep,
    so the omission is not a mismatch and must not force a 59 GB reconversion.
    Any other text must match exactly, which is what makes the marker the
    receipt a rerun can refuse on (#354).
    """
    text, expected = text.strip(), expected.strip()
    if text == expected: return True
    try: described = json.loads(expected)
    except json.JSONDecodeError: return False
    return (text == LEGACY_MARKER and described.get("pass_only") is True and described.get("mac") == 1)


def calibration_current(result: Path, converted: Path, *, maf: float, max_missing: float,
                        replicates: int) -> bool:
    """Whether ``result`` measured this conversion under this run's settings.

    A result is current only when it is newer than the chromosome's ``.complete``
    marker and records the same MAF floor, call-rate ceiling and replicate count.
    Changing any of those leaves the conversion -- and so its marker -- untouched,
    and a result measured from an earlier conversion is not a measurement of this
    one (#354).
    """
    if not (converted.exists() and result.exists()
            and result.stat().st_mtime > converted.stat().st_mtime):
        return False
    try:
        recorded = json.loads(result.read_text()).get("settings") or {}
    except (OSError, json.JSONDecodeError):
        return False
    return all(recorded.get(name) == value for name, value in
               (("maf_threshold", maf), ("max_missing_rate", max_missing), ("replicates", replicates)))


def panel_summary(out: Path, regions_file: Path, calibration: list[dict[str, str]], run: Path, *,
                  maf: float, max_missing: float, replicates: int, n_individuals: int) -> dict[str, object]:
    """The panel as it stands, over every invocation so far.

    Declared blocks come from the full regions file, not from the --chromosomes
    subset this invocation builds: a genome-wide panel's summary names every
    block the panel declares, and a block this host never touched is reported
    from what is on disk rather than left out. Status is read off the disk --
    provenance means built, a recorded "no variants remain" means empty, and
    anything else is a failure -- because only the files survive across runs.
    A verification report counts only when it is younger than the provenance of
    the block it verified: a rebuilt block is unverified until re-verified, and
    saying so beats crediting its predecessor's report (#354). Calibration
    follows the same rule against the chromosome's conversion marker and the
    settings it recorded: only a newer result measured under this run's MAF
    floor, call-rate ceiling and replicate count is a measurement, a step that
    ran and left none is reported as failed with its log, and a result no
    attempt this run credited is stale.
    """
    with regions_file.open(newline="") as fh: regions = list(csv.DictReader(fh, delimiter="\t"))
    failed: dict[str, str] = {}
    failures = out / "panel/failures.tsv"
    for line in (failures.read_text().splitlines() if failures.exists() else []):
        label, _, error = line.split("\t", 2)
        failed[label] = error  # a later attempt's error replaces an earlier one
    blocks: dict[str, object] = {}
    for row in regions:
        label, report = block_label(row), out / "verify" / f"{block_label(row)}.json"
        base = out / "panel/AMR" / row["chr"] / f"{row['start']}-{row['end']}"
        provenance = base.with_suffix(".provenance.json")
        if provenance.exists():
            p = json.loads(provenance.read_text())
            current = report.exists() and report.stat().st_mtime > provenance.stat().st_mtime
            v = json.loads(report.read_text()) if current else {"failures": ["not_verified"]}
            blocks[label] = {"status": "built", "verification_failures": v["failures"], "provenance": p,
                             **{k: v.get(k) for k in ("rank", "components_at_thresh", "achieved_variance",
                                                      "condition_number", "binding_relative_error")}}
        else:
            error = failed.get(f"AMR/{row['chr']}/{row['start']}-{row['end']}", "not built")
            blocks[label] = {"status": "empty" if "no variants remain" in error else "failed", "error": error}
    built_blocks = [b for b in blocks.values() if b["status"] == "built"]
    classes = ("n_variants_input", "n_variants_all_missing", "n_variants_invariant", "n_variants_below_floor",
               "n_variants_high_missing", "n_variants_alid_collision", "n_variants_zero_variance",
               "n_variants_retained")
    calibrations: dict[str, object] = {}
    for row in calibration:
        label, result = block_label(row), out / "calibration" / f"{block_label(row)}.json"
        converted = out / "pgen/AMR" / f"chr{row['chr']}.complete"
        log = run / "logs" / f"calibrate_{label}.log"
        # The same freshness rule the run step resumes on: a result measured
        # from an earlier conversion, or under other settings, is not a
        # measurement of this one.
        current = calibration_current(result, converted, maf=maf, max_missing=max_missing,
                                      replicates=replicates)
        if current:
            calibrations[label] = calibration_summary(json.loads(result.read_text()))
        elif log.exists():
            # The step ran and left no current result, so the file on disk (if
            # any) measures another conversion or other QC: name the log rather
            # than publishing it (a result measured from an earlier conversion
            # is not a measurement of this one, #354).
            calibrations[label] = {"failed": str(log)}
        else:
            # Nothing ran, so what is on disk was not measured from this
            # conversion and must not read as one.
            calibrations[label] = {"stale": str(result)}
    underresolved = out / "verify/underresolved_0.9.txt"
    return {
        "blocks_declared": len(regions),
        "blocks_by_status": {s: sum(b["status"] == s for b in blocks.values()) for s in ("built", "empty", "failed")},
        "blocks_failing_verification": sorted(k for k, b in blocks.items()
                                              if b["status"] == "built" and b["verification_failures"]),
        "underresolved_at_0.9": [l for l in underresolved.read_text().splitlines() if l] if underresolved.exists() else [],
        "variant_totals": {c: sum(b["provenance"][c] for b in built_blocks) for c in classes},
        "floor_as_approved": all(b["provenance"]["maf_threshold"] == maf and b["provenance"]["mac_threshold"] is None
                                 and b["provenance"]["max_missing_rate"] == max_missing
                                 and b["provenance"].get("alid_collision_rule") == "keep_highest_maf"
                                 and b["provenance"]["n_individuals"] == n_individuals for b in built_blocks),
        "calibration": calibrations,
        "blocks": blocks,
    }


def require_dense(source: Path, chromosomes: Iterable[str]) -> Path | None:
    """MT's dense chrM VCF when MT is requested (refused, naming it, when absent), else None."""
    if "MT" not in chromosomes: return None
    dense = source / MT_DENSE
    if not dense.exists():
        raise SystemExit(f"MT needs {dense} (the dense chrM VCF `scripts/ld/export_mt_dense_vcf.py` writes)")
    return dense


def convert_haploid_amr(chrom: str, source: Path, out: Path, members: Path, threads: int, memory_mb: int,
                        run: Callable[..., object]) -> None:
    """Y or MT of the AMR panel by the engine's conversion, from the frozen AMR keep. Y takes the frozen sex file
    (the engine keeps the males); MT takes the hard calls `mt-calls` wrote under ``out``."""
    convert_haploid(chrom, out / MT_CALLS if chrom == "MT" else source / VCF.format(chrom), members / "AMR.keep",
                    out / "pgen/AMR" / f"chr{chrom}", "AMR", members / "AMR.sex" if chrom == "Y" else None, "plink2",
                    threads, memory_mb, run=run)


def conversion_receipt(out: Path, chromosomes: Iterable[str]) -> dict[str, object]:
    """What the run's receipt says of the conversions: plink2's account for the chromosomes converted here, X's count
    of heterozygous male calls set missing, and, for Y and MT, the engine's recorded drops (counts and hashes)."""
    pgen = out / "pgen/AMR"
    return {"conversion": {c: conversion_counts(conversion_log(pgen / f"chr{c}")) for c in chromosomes if c not in HAPLOID},
            "haploid_conversion": {c: json.loads((pgen / f"chr{c}.conversion.json").read_text())["provenance"]
                                   for c in chromosomes if c in HAPLOID},
            "haploid_het": {c: json.loads((pgen / f"chr{c}.haploid_het.json").read_text())
                            for c in chromosomes if (pgen / f"chr{c}.haploid_het.json").exists()}}


def conversion_log(prefix: Path) -> Path:
    """The log that holds plink2's account of the VCF read: X's is its first step's (``.x1``)."""
    first = Path(f"{prefix}.x1.log")
    return first if first.exists() else Path(f"{prefix}.log")


def conversion_counts(log: Path) -> list[str]:
    """plink2's own account of what conversion loaded, filtered and kept."""
    return [line.strip() for line in log.read_text().splitlines()
            if "variant" in line and any(ch.isdigit() for ch in line) and "--" not in line[:2]]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--reference-root", type=Path, default=Path("/data/opengwasdb/reference/hgdp1kgp-hg38"),
                    help="Cache root holding source/ (the AMR members are derived, not read from it)")
    ap.add_argument("--out", type=Path, required=True,
                    help="Panel root; reused across invocations so the build resumes. There is no default: the published "
                         f"panel's directory ({PUBLISHED}) is refused, so a run never rewrites the published AMR panel's (formerly OGL-00017) members or blocks")
    ap.add_argument("--regions", type=Path, default=AMR / "ld_regions_hg38.amr.tsv",
                    help="The autosomal blocks")
    ap.add_argument("--non-autosomal", type=Path, default=NON_AUTOSOMAL,
                    help="The X, Y and MT blocks, appended (relabelled AMR) when --chromosomes names any of them")
    ap.add_argument("--mapping", type=Path, default=AMR / "populations_to_superpop.tsv")
    ap.add_argument("--samples", type=Path, default=AMR / "phase3-amr-samples.tsv")
    ap.add_argument("--calibration-blocks", type=Path, default=PILOT / "blocks.tsv")
    ap.add_argument("--chromosomes", nargs="+", default=DEFAULT_CHROMOSOMES)
    ap.add_argument("--maf", type=float, default=.01); ap.add_argument("--max-missing", type=float, default=.2)
    ap.add_argument("--readers", type=int, default=2, help="Chromosome VCFs read at once (the epic allows two)")
    ap.add_argument("--plink-threads", type=int, default=4); ap.add_argument("--plink-memory-mb", type=int, default=16000)
    ap.add_argument("--jobs", type=int, default=8, help="Blocks constructed or verified at once")
    ap.add_argument("--replicates", type=int, default=20); ap.add_argument("--cpus", type=int, default=16)
    ap.add_argument("--ancestry-reference", type=Path, default=ANCESTRY_REFERENCE,
                    help="UKB ancestry-mixture reference the orientation gate measures against")
    ap.add_argument("--orientation-blocks", type=int, default=5)
    ap.add_argument("--min-orientation-matches", type=int, default=1000)
    args = ap.parse_args()
    if args.out.resolve().is_relative_to(PUBLISHED.resolve()):
        raise SystemExit(f"--out {args.out} is at or inside the published AMR panel, formerly OGL-00017 ({PUBLISHED}). Give a new directory")
    affinity = len(os.sched_getaffinity(0))
    if affinity > args.cpus:
        raise SystemExit(f"run under taskset with at most {args.cpus} CPUs (affinity is {affinity})")
    if args.readers * args.plink_threads > args.cpus or args.jobs > args.cpus:
        raise SystemExit("--readers x --plink-threads and --jobs must each fit in --cpus")
    if not Path(np.__file__).is_relative_to(sys.prefix):
        raise SystemExit(f"numpy is imported from outside the environment ({np.__file__}); set PYTHONNOUSERSITE=1")
    for variable in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ[variable] = "1"
    source, out = args.reference_root / "source", args.out
    with args.regions.open(newline="") as fh: declared = list(csv.DictReader(fh, delimiter="\t"))
    # X, Y and MT's blocks are in their own file, not in the autosomal one the published panel names (#428).
    extra_regions = bool(set(args.chromosomes).intersection(NON_AUTOSOMES))
    if extra_regions:
        from make_non_autosomal_regions import extend_regions
        declared = extend_regions(declared, args.non_autosomal, "AMR", list(NON_AUTOSOMES))
    regions = [r for r in declared if r["chr"] in set(args.chromosomes)]
    cohort = source / cohort_name(args.chromosomes)
    with args.calibration_blocks.open(newline="") as fh:
        calibration = [r for r in csv.DictReader(fh, delimiter="\t") if r["chr"] in set(args.chromosomes)]
    chromosomes = ordered_chromosomes(regions)
    # Everything that can refuse the run does so before anything is written.
    receipt: dict[str, object] = {
        "ticket": "opengwas/opengwasdb-stores#241", "started_utc": utc(), "argv": sys.argv,
        "revision": revision(), "environment": environment(),
        "qc": {"pass_only": True, "maf_threshold": args.maf, "max_missing_rate": args.max_missing,
               "alid_collision_rule": "keep_highest_maf", "conversion_mac": 1},
        # The AMR build reads no EUR.keep: its members are derived from the
        # cohort and the population policy, so an EUR control member list is
        # not an input of this panel (#354).
        "inputs": {str(p): sha256_of(p) for p in (args.regions, args.mapping, args.samples, args.calibration_blocks,
                                               cohort, source / META, *([args.non_autosomal] if extra_regions else []))}}
    run = out / "runs" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for directory in ("tmp", "members", "pgen/AMR", "panel", "verify", "calibration"):
        (out / directory).mkdir(parents=True, exist_ok=True)
    # The blocks this run builds, read by run_panels. It lives in the run
    # directory because it is that invocation's subset of the declared panel:
    # a rerun with other --chromosomes must not inherit the previous one.
    run.mkdir(parents=True, exist_ok=True)
    regions_file = run / "regions.tsv"
    with regions_file.open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(regions[0]), delimiter="\t", lineterminator="\n")
        writer.writeheader(); writer.writerows(regions)
    declared_file = args.regions
    if extra_regions:
        # The summary counts all declared blocks, including across separate X/Y/MT invocations.
        declared_file = run / "regions.declared.tsv"
        with declared_file.open("w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(declared[0]), delimiter="\t", lineterminator="\n")
            writer.writeheader()
            writer.writerows(declared)
    env = {**os.environ, "TMPDIR": str(out / "tmp"), "PYTHONNOUSERSITE": "1"}
    steps, py, members = Steps(run, env), sys.executable, out / "members"
    summary: dict[str, object] = {}
    try:
        # 1. Membership, computed fresh in the run directory and then frozen
        # against the panel's own members/, so a rerun cannot compare the panel
        # with itself. Then preflight.
        candidate = run / "members"
        steps.run("membership", [py, str(HERE / "make_membership.py"), "--cohort", str(cohort),
                                 "--mapping", str(args.mapping), "--panels", "AMR", "--samples", str(args.samples),
                                 "--out", str(candidate), "--chromosomes", *args.chromosomes])
        expected_marker = conversion_marker(pass_only=True, mac=1, members_sha=sha256_of(candidate / "AMR.keep"))
        # A converted chromosome whose marker records another conversion stops
        # the run here, before members/ or any converted file is touched.
        pending: list[str] = []
        for chrom in chromosomes:
            marker = out / "pgen/AMR" / f"chr{chrom}.complete"
            # Y and MT always go to the engine, which reuses a current fileset by its own stamp.
            if chrom in HAPLOID: pending.append(chrom); continue
            if not marker.exists(): pending.append(chrom); continue
            if not marker_matches(marker.read_text(), expected_marker):
                raise SystemExit(f"pgen/AMR/chr{chrom}.complete records a different conversion "
                                 f"({marker.read_text().strip()}); refusing to reconvert chr{chrom}")
        keep_sha = freeze_membership(candidate, members, chromosomes)
        amr = read_ids(members / "AMR.keep")
        receipt["membership"] = {**reconcile_membership(amr, args.samples, cohort,
                                                        source / META), "amr_keep_sha256": keep_sha}
        dense = require_dense(source, chromosomes)
        receipt["sources"] = preflight_sources(source, chromosomes, amr)

        # 2. Conversion, at most --readers chromosome VCFs at once.
        mt_calls = out / MT_CALLS
        if dense is not None:
            mt_calls.parent.mkdir(parents=True, exist_ok=True)
            steps.run("mt_calls", mt_calls_command(dense, mt_calls))

        def convert(chrom: str) -> None:
            prefix = out / "pgen/AMR" / f"chr{chrom}"
            step = 0
            if chrom in HAPLOID:
                convert_haploid_amr(chrom, source, out, members, args.plink_threads, args.plink_memory_mb,
                                    lambda cmd, **_: steps.run(f"convert_chr{chrom}", list(cmd)))
                return

            def run(cmd) -> None:
                nonlocal step
                step += 1
                steps.run(f"convert_chr{chrom}" if step == 1 else f"convert_chr{chrom}_{step}", list(cmd))
            convert_chromosome(
                Path("plink2"), source / VCF.format(chrom), members / "AMR.keep", prefix, 1,
                args.plink_threads, args.plink_memory_mb, pass_only=True,
                sex=members / "AMR.sex" if chrom in NEEDS_SEX else None,
                x_par=chrom == "X", males=members / "AMR.males.keep" if chrom == "X" else None, run=run)
            for suffix in (".pgen", ".pvar.zst", ".psam"):
                if not Path(f"{prefix}{suffix}").exists(): raise SystemExit(f"conversion wrote no {prefix}{suffix}")
            Path(f"{prefix}.complete").write_text(expected_marker)
        run_all(convert, pending, args.readers)
        receipt.update(conversion_receipt(out, chromosomes))

        # 3. Construction.
        steps.run("construct", [py, str(HERE / "run_panels.py"), "--genotype-root", str(out / "pgen"),
                                "--reference-root", str(out / "panel"), "--regions", str(regions_file),
                                "--members", str(members), "--ancestries", "AMR", "--jobs", str(args.jobs),
                                "--maf", str(args.maf), "--max-missing", str(args.max_missing),
                                "--ancestry-reference", str(args.ancestry_reference),
                                "--orientation-blocks", str(args.orientation_blocks),
                                "--min-orientation-matches", str(args.min_orientation_matches)])
        # 4. Verification of every built block not already verified clean since it was built.
        def base(row: dict[str, str]) -> Path: return out / "panel/AMR" / row["chr"] / f"{row['start']}-{row['end']}"
        def verified(row: dict[str, str]) -> bool:
            report, provenance = out / "verify" / f"{block_label(row)}.json", base(row).with_suffix(".provenance.json")
            return (report.exists() and report.stat().st_mtime > provenance.stat().st_mtime
                    and not json.loads(report.read_text())["failures"])
        built = [r for r in regions if base(r).with_suffix(".provenance.json").exists()]
        def verify(row: dict[str, str]) -> None:
            steps.run(f"verify_{block_label(row)}", [
                py, str(HERE / "verify_block.py"), "--pfile", str(out / "pgen/AMR" / f"chr{row['chr']}"),
                "--keep", str(members / "AMR.keep"), "--chrom", row["chr"], "--start", row["start"],
                "--end", row["end"], "--base", str(base(row)),
                "--out", str(out / "verify" / f"{block_label(row)}.json")], check=False)
        run_all(verify, [r for r in built if not verified(r)], args.jobs)
        steps.run("underresolved_0.9", [py, str(HERE / "find_underresolved_blocks.py"), "--panel", str(out / "panel"),
                                        "--ancestry", "AMR", "--thresh", "0.9",
                                        "--out", str(out / "verify/underresolved_0.9.txt")])

        # 5. Held-out calibration on the pilot's blocks, under the final QC. A
        # result newer than the conversion it was measured from and recorded
        # under the same settings is reused: it costs replicates x two panels
        # per block, and nothing else changed.
        for row in calibration:
            label, result = block_label(row), out / "calibration" / f"{block_label(row)}.json"
            converted = out / "pgen/AMR" / f"chr{row['chr']}.complete"
            if calibration_current(result, converted, maf=args.maf, max_missing=args.max_missing,
                                   replicates=args.replicates):
                continue
            # check=False: a failed calibration is reported as {"failed": log} in
            # the summary, not a reason to abandon the rest of the panel.
            steps.run(f"calibrate_{label}", [
                py, str(HERE / "heldout_calibration.py"), "--pfile", str(out / "pgen/AMR" / f"chr{row['chr']}"),
                "--keep", str(members / "AMR.keep"), "--chrom", row["chr"], "--start", row["start"],
                "--end", row["end"], "--cohort", str(cohort), "--maf", str(args.maf),
                "--max-missing", str(args.max_missing), "--replicates", str(args.replicates),
                "--out", str(result)], check=False)

        # 6. The recurrence guard (#348): the finished panel's EAF must be the
        # frequency of its EA, measured against an independent reference. This
        # is the last thing that can refuse the run.
        finish_panel(out, args, receipt)

        # The panel as it stands, over every invocation so far.
        summary = panel_summary(out, declared_file, calibration, run, maf=args.maf,
                                max_missing=args.max_missing, replicates=args.replicates,
                                n_individuals=len(amr))
        receipt["status"] = "completed"
    except BaseException as exc:
        receipt["status"] = f"stopped: {exc}"
        raise
    finally:
        receipt["ended_utc"] = utc(); receipt["steps"] = steps.records
        receipt["peak_step_rss_mb"] = max((s["max_rss_mb"] for s in steps.records), default=None)
        receipt["output_bytes"] = {p.name: directory_bytes(p) for p in sorted(out.iterdir()) if p.is_dir() and p.name != "runs"}
        (run / "receipt.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
        if summary:
            for path in (run / "summary.json", out / "summary.json"):
                path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"out": str(out), "run": str(run), "status": receipt["status"],
                      "blocks_by_status": summary.get("blocks_by_status")}))
    return 0


if __name__ == "__main__": raise SystemExit(main())
