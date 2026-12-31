#!/usr/bin/env python3
"""Hermetic stand-in for `opengwasdb resolve-analyses` (issue #153 tests).

It reproduces only the resolver's *contract* that the registry depends on:
one atomic ``{analysis_id}.json`` record per manifest row plus a deterministic
``index.json`` in manifest order, with fingerprint inputs that let a caller
verify the record was produced against the manifest it is finalising, and
``--resume`` semantics that skip a record whose fingerprint still matches.

The statistical outcomes are supplied by a JSON file through
``FAKE_RESOLVER_OUTCOMES`` (keyed by ``analysis_id``); ``FAKE_RESOLVER_FAIL_AFTER``
makes it exit non-zero after writing that many records, to test interruption;
``FAKE_RESOLVER_LOG`` names a file it appends each Analysis it actually resolves
to (not the ones it resumes), so a test can see what a run re-resolved;
``FAKE_RESOLVER_PAUSE_FILE`` holds it before it writes anything;
``FAKE_RESOLVER_VERSION`` and ``FAKE_RESOLVER_GIT_HASH`` are the opengwasdb
version and commit it reports. Its record
metrics vary per resolution, as the real resolver's timings do.
Like the real resolver it re-runs a ``controlled_failure`` record even under
``--resume``. A BESD row (``opengwasdb.besd``) must name its ``source_probe_id`` and
any other must not, and its record binds the probe and the size and mtime of each
member file of the file set ``source_file`` is the prefix of, as the pinned
resolver's does (``source_member_files``, opengwasdb#282); the index lists each
file set it resolved that invocation under ``source_measurements``.
It computes no ancestry, alignment or SD -- that stays OpenGWASDB's, and the
real resolver is exercised upstream.
"""

from __future__ import annotations

import csv
import hashlib
import importlib.metadata
import json
import os
import sys
import time
from pathlib import Path

RECORD_SCHEMA_VERSION = 1
BESD_CAPABILITY = "opengwasdb.besd"
BESD_MEMBER_SUFFIXES = (".besd", ".epi", ".esi")


def _opengwasdb_version() -> str:
    # A stand-in for another engine's resolver reports that engine's version (#557).
    if os.environ.get("FAKE_RESOLVER_VERSION"):
        return os.environ["FAKE_RESOLVER_VERSION"]
    try:
        return importlib.metadata.version("opengwasdb")
    except Exception:
        return "0.0.0"


#: The distribution version the registry's resolution contract cross-checks, so a
#: stand-in resolver must report the same one the installed environment has.
TOOL_VERSION = _opengwasdb_version()
#: The commit it reports; ``FAKE_RESOLVER_GIT_HASH`` names another engine's (#557).
GIT_HASH = os.environ.get("FAKE_RESOLVER_GIT_HASH") or "testgithash"
DEFAULT_OUTCOME = {
    "status": "success",
    "assigned_ancestry": "EUR",
    "gate_reason": "ok",
    # The pinned upstream EafOrientationOutcome vocabulary is
    # passed|failed|unverified; a genuine assignment records `passed`.
    "eaf_orientation": "passed",
    "sd_status": "estimated",
    "sd": 1.0,
    "sd_dispersion": 0.05,
}


def fingerprint_digest(fingerprints: dict) -> str:
    clean = {k: v for k, v in fingerprints.items() if k != "fingerprint_digest"}
    payload = json.dumps(clean, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _required_sha256(value: object, flag: str) -> str:
    """Hash a required reference file, failing as the real resolver does."""
    path = Path(str(value)) if value else None
    if path is None or not path.is_file():
        raise SystemExit(f"fake resolver: {flag} {value!r} is not a file")
    return sha256_file(path)


def parse_args(argv: list[str]) -> dict:
    manifest = argv[0]
    records_dir = argv[1]
    options: dict[str, object] = {"resume": False, "n_workers": 1}
    i = 2
    flags = {
        "--ancestry-reference": "ancestry_reference",
        "--ancestry-groups": "ancestry_groups",
        "--reference-build": "reference_build",
        "--extraction-panel": "extraction_panel",
        "--variant-reference": "variant_reference",
        "--af-reference": "af_reference",
        "--default-source-reader-capability": "capability",
        "--maf-floor": "maf_floor",
        "--tau": "tau",
        "--delta": "delta",
        "--n-min": "n_min",
        "--residual-max": "residual_max",
        "--evidence-sample": "evidence_sample",
        "--n-workers": "n_workers",
        "--reference-version": "reference_version",
        "--column-map": "column_map",
        "--chain-file": "chain_file",
    }
    while i < len(argv):
        token = argv[i]
        if token == "--resume":
            options["resume"] = True
            i += 1
            continue
        if token == "--largest-first" or token == "--manifest-order":
            options["largest_first"] = token == "--largest-first"
            i += 1
            continue
        if token in flags:
            value = argv[i + 1]
            key = flags[token]
            if key == "af_reference":
                options.setdefault("af_reference", [])
                options["af_reference"].append(value)  # type: ignore[union-attr]
            else:
                options[key] = value
            i += 2
            continue
        raise SystemExit(f"fake resolver: unknown argument {token!r}")
    options["manifest"] = manifest
    options["records_dir"] = records_dir
    return options


def besd_member_stats(prefix: str) -> dict:
    """Size and mtime of each member file, ``None`` for one that is missing."""
    stats = {}
    for suffix in BESD_MEMBER_SUFFIXES:
        try:
            stat = Path(f"{prefix}{suffix}").stat()
            stats[suffix] = {"bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns}
        except OSError:
            stats[suffix] = {"bytes": None, "mtime_ns": None}
    return stats


def chain_fingerprint(options: dict) -> dict:
    """The ``assembly.chain_*`` fingerprint, as the real resolver records it."""
    chain = options.get("chain_file")
    if chain is None:
        return {"chain_file": None, "chain_sha256": None, "chain_bytes": None, "chain_mtime_ns": None}
    path = Path(str(chain))
    if not path.is_file():
        raise SystemExit(f"fake resolver: liftover chain file not found: {path}")
    stat = path.stat()
    return {
        "chain_file": str(path),
        "chain_sha256": sha256_file(path),
        "chain_bytes": stat.st_size,
        "chain_mtime_ns": stat.st_mtime_ns,
    }


def column_map_fingerprint(options: dict) -> dict | None:
    """``{name, sha256}`` of ``--column-map``, from OpenGWASDB's own loader as the real resolver does."""
    spec = options.get("column_map")
    if spec is None:
        return None
    from opengwasdb.readers.column_map import ColumnMapError, load_column_map

    try:
        return load_column_map(str(spec)).fingerprint()
    except ColumnMapError as exc:
        raise SystemExit(f"fake resolver: {exc}")


def compute_fingerprints(row: dict, options: dict) -> dict:
    source_path = Path(row["source_file"])
    file_bytes = source_path.stat().st_size if source_path.is_file() else None
    file_mtime_ns = source_path.stat().st_mtime_ns if source_path.is_file() else None
    size_bytes = int(row["size_bytes"]) if row.get("size_bytes") else None
    sample_size = float(row["sample_size"]) if row.get("sample_size") else None
    fingerprints = {
        "source_file": row["source_file"],
        "source_recorded_sha256": row.get("checksum") or None,
        "source_recorded_bytes": size_bytes,
        "source_file_bytes": file_bytes,
        "source_file_mtime_ns": file_mtime_ns,
        # Both builds, as the real resolver fingerprints them: a record measured
        # under one is not resumed under another (opengwasdb#277).
        "assembly": {
            "source_build": row.get("source_genome_build"),
            "reference_build": options["reference_build"],
            **chain_fingerprint(options),
        },
        "opengwasdb_version": TOOL_VERSION,
        "opengwasdb_git_hash": GIT_HASH,
        "ancestry_reference_id": Path(str(options.get("ancestry_reference", "reference"))).name,
        # Content hashes, as the real resolver records them, so a changed
        # reference invalidates a resumed record here as it does upstream.
        "ancestry_reference_sha256": _required_sha256(
            options.get("ancestry_reference"), "--ancestry-reference"
        ),
        "ancestry_groups_sha256": _required_sha256(
            options.get("ancestry_groups"), "--ancestry-groups"
        ),
        "extraction_panel_sha256": None,
        "extraction_panel_variants": None,
        "af_references": [],
        "resolution_config": {
            "original_sd_method": row.get("original_sd_method", ""),
            "stored_effect_scale": row.get("stored_effect_scale", ""),
            "sample_size": sample_size,
            "source_reader_capability": row.get("source_reader_capability", ""),
            "p_value_test": row.get("p_value_test"),
            "maf_floor": float(options.get("maf_floor", 0.01)),
            "evidence_sample": int(options.get("evidence_sample", 20000)),
            "gates": {
                "tau": float(options.get("tau", 0.5)),
                "delta": float(options.get("delta", 0.2)),
                "n_min": int(options.get("n_min", 5000)),
                "residual_max": float(options.get("residual_max", 0.06)),
                "orientation_flip_r": float(options.get("orientation_flip_r", -0.5)),
                "sum_to_one_penalty": 1.0,
            },
        },
    }
    # The map a mapped row was read through, by checksum (opengwasdb#281): absent,
    # not null, for every other row, so their digests are what they were.
    capability = row.get("source_reader_capability") or options.get("capability")
    column_map = column_map_fingerprint(options)
    if column_map is not None and capability == "opengwasdb.column-map":
        fingerprints["resolution_config"]["column_map"] = column_map
    if row.get("imputation_score_column"):
        fingerprints["resolution_config"].update({
            "info_score_threshold": float(row["info_score_threshold"]),
            "imputation_score_column": row["imputation_score_column"],
            "imputation_score_kind": row["imputation_score_kind"],
            "imputation_score_provenance": row["imputation_score_provenance"],
        })
    if row.get("maf_threshold") not in (None, "", "NaN"):
        fingerprints["resolution_config"]["maf_threshold"] = float(row["maf_threshold"])
    if row.get("eaf_source") == "reference_panel":
        # opengwasdb ADR 0123: bound only for the LD panel's frequencies.
        fingerprints["resolution_config"]["eaf_source"] = "reference_panel"
        fingerprints["resolution_config"]["declared_ancestry"] = row.get("assigned_ancestry") or None
    if row.get("source_probe_id"):
        fingerprints["source_member_files"] = besd_member_stats(row["source_file"])
        fingerprints["resolution_config"]["source_probe_id"] = row["source_probe_id"]
    fingerprints["fingerprint_digest"] = fingerprint_digest(fingerprints)
    return fingerprints


def ancestry_payload(outcome: dict) -> dict:
    assigned = outcome.get("assigned_ancestry")
    return {
        "assigned_ancestry": assigned,
        "dominant_superpop": outcome.get("dominant_superpop", assigned),
        "dominant_proportion": 0.9 if assigned else 0.2,
        "runner_up_margin": 0.7 if assigned else 0.1,
        "af_overlap": outcome.get("af_overlap", 100000),
        "residual": outcome.get("residual", 0.01),
        "gate_reason": outcome.get("gate_reason", "ok"),
        "eaf_orientation": outcome.get("eaf_orientation", "passed"),
        "eaf_orientation_r": outcome.get("eaf_orientation_r", 0.99),
        "superpop_composition": {assigned: 0.9} if assigned else {},
        "fine_composition": {},
    }


def phenotype_sd_payload(outcome: dict) -> dict:
    sd_status = outcome.get("sd_status", "estimated")
    reason = outcome.get("sd_reason")
    estimate = None
    if sd_status == "estimated":
        estimate = {
            "sd": outcome.get("sd", 1.0),
            "dispersion": outcome.get("sd_dispersion", 0.05),
            "method": "estimated_from_source_maf",
            "notes": outcome.get("sd_notes", ""),
        }
    return {
        "status": sd_status,
        "reason": reason,
        "estimate": estimate,
        "reference_id": outcome.get("reference_id", ""),
        "n_evidence_considered": 2000,
        "n_estimate_inputs": 1800 if estimate else 0,
        "evidence_sampled": False,
    }


def info_score_state(row: dict, outcome: dict) -> str:
    """The state a real resolver would report for this row (stores #175).

    A declared score defaults to the state its threshold implies (zero is
    `disabled`, positive is `filtered`); a declared row with no usable scores is
    `no_usable_scores` and is retained by the registry (#176); an undeclared row
    has no policy and is `legacy_absent`. Tests override it through the outcome
    to simulate an unavailable record.
    """
    if "info_score_state" in outcome:
        return outcome["info_score_state"]
    if not row.get("imputation_score_column"):
        return "legacy_absent"
    if int(outcome.get("info_rows_usable", 2000)) == 0:
        return "no_usable_scores"
    return "disabled" if float(row.get("info_score_threshold") or 0) == 0 else "filtered"


def maf_state(row: dict, outcome: dict) -> str:
    """The resolver MAF state for this row (stores #176).

    A numeric request is `disabled` (zero) or `filtered` (positive); a literal
    NaN or absent request is `unavailable`. Tests override it through the
    outcome to simulate a record that did not apply the floor.
    """
    if "maf_state" in outcome:
        return outcome["maf_state"]
    value = row.get("maf_threshold")
    if value in (None, "", "NaN"):
        return "unavailable"
    return "disabled" if float(value) == 0 else "filtered"


def scan_diagnostics(row: dict, options: dict, outcome: dict) -> dict:
    """The additive diagnostics a v1 resolver record carries (stores #175)."""
    rows_read = outcome.get("rows_read", 2000)
    ancestry_n = outcome.get("ancestry_rows_read", rows_read)
    ancestry_matched = outcome.get("ancestry_reference_rows_matched", ancestry_n)
    build_eligible = outcome.get("build_eligible_rows", rows_read)
    diagnostics = {
        "source_file": row["source_file"],
        "rows_read": rows_read,
        "ancestry_sites": ancestry_n,
        "stop_reason": outcome.get("stop_reason", "eof"),
        "ancestry_rows_read": ancestry_n,
        "ancestry_stop_reason": "eof",
        "ancestry_reference_rows_matched": ancestry_matched,
        "variant_reference_rows_matched": outcome.get(
            "variant_reference_rows_matched", rows_read
        ),
        "canonical_rows_observed": outcome.get("canonical_rows_observed", rows_read),
        "canonical_rows_retained": outcome.get("canonical_rows_retained", rows_read),
        "info_rows_below_threshold": outcome.get("info_rows_below_threshold", 0),
        "info_rows_missing": outcome.get("info_rows_missing", 0),
        "info_rows_malformed": outcome.get("info_rows_malformed", 0),
        "info_rows_nonfinite": outcome.get("info_rows_nonfinite", 0),
        "info_rows_out_of_range": outcome.get("info_rows_out_of_range", 0),
        "info_rows_usable": outcome.get("info_rows_usable", 2000),
        "info_score_state": info_score_state(row, outcome),
        "maf_state": maf_state(row, outcome),
        "maf_rows_below_threshold": outcome.get("maf_rows_below_threshold", 0),
        "maf_rows_missing": outcome.get("maf_rows_missing", 0),
        "build_eligible_rows": build_eligible,
    }
    if options.get("variant_reference"):
        # The partition defaults to the pre-INFO matched count so a fixture can
        # still project off-reference overflow by varying that one number.
        on = outcome.get(
            "build_eligible_rows_on_variant_reference",
            min(build_eligible, diagnostics["variant_reference_rows_matched"]),
        )
        diagnostics["build_eligible_rows_on_variant_reference"] = on
        diagnostics["build_eligible_rows_off_variant_reference"] = outcome.get(
            "build_eligible_rows_off_variant_reference", build_eligible - on
        )
    else:
        diagnostics["build_eligible_rows_on_variant_reference"] = None
        diagnostics["build_eligible_rows_off_variant_reference"] = None
    # The medians, and opengwasdb ADR 0124's exact counts beside them, which every record of
    # an engine from 0.45.0 carries. ``hits_measured: False`` writes a record without the
    # counts, as an earlier build's is; ``hits_disagree: None`` one whose verdict is null.
    if outcome.get("effect_consistency_refused"):
        # The record's measurement as opengwasdb#510's resolver writes it for an
        # Analysis whose stored z contradicts its source's own p-value.
        measured = {"median_abs_delta": 1732.0, "median_delta": 1732.0, "refused": True,
                    "refused_by": "median_abs_delta"}
    else:
        measured = {"median_abs_delta": 0.01, "median_delta": 0.0, "refused": False, "refused_by": None}
    diagnostics["effect_consistency"] = {
        "n_rows_considered": rows_read, "n_rows_compared": rows_read, "sampled": False,
        "skip_reason": None, **measured,
    }
    if outcome.get("hits_measured", True):
        disagree = outcome.get("hits_disagree", False)
        diagnostics["effect_consistency"].update({
            "n_hits_z": 4610 if disagree else 12, "n_hits_p": 596 if disagree else 12,
            "n_z_only_far": 4014 if disagree else 0, "n_p_only_far": 0,
            "n_rows_scanned": rows_read, "hits_disagree": disagree,
            "se_from_p_value": 0.0,
        })
    return diagnostics


def record_for(row: dict, options: dict, outcome: dict) -> dict:
    fingerprints = compute_fingerprints(row, options)
    if outcome.get("opengwasdb_version"):
        # A record another build wrote, kept for an Analysis nothing has changed (#643).
        fingerprints["opengwasdb_version"] = outcome["opengwasdb_version"]
        fingerprints["fingerprint_digest"] = fingerprint_digest(fingerprints)
    status = outcome.get("status", "success")
    # A declared score with no usable scores is no longer a controlled failure:
    # every row is retained and the record reports info_score_state
    # `no_usable_scores` (#176), which the registry reads as no evidence.
    if status != "success":
        return {
            "record_schema_version": RECORD_SCHEMA_VERSION,
            "analysis_id": row["analysis_id"],
            "status": "controlled_failure",
            "fingerprints": fingerprints,
            "diagnostics": scan_diagnostics(row, options, outcome),
            "ancestry": None,
            "phenotype_sd": None,
            "error": outcome.get("error", "simulated source failure"),
            "warnings": [],
            "metrics": _metrics(),
        }
    if row.get("original_sd_method") == "declared_standardised":
        # As the engine reports a tier that declares its scale: nothing to estimate.
        outcome = {**outcome, "sd_status": "skipped", "sd_reason": "scale_already_declared"}
    ancestry, phenotype_sd = ancestry_payload(outcome), phenotype_sd_payload(outcome)
    if row.get("eaf_source") == "reference_panel":
        # No fit: the publication's super-population stands (opengwasdb ADR 0123), and an
        # SD is estimated from the frequencies the file holds, which are the panel's.
        declared = row.get("assigned_ancestry") or None
        ancestry.update(assigned_ancestry=declared, dominant_superpop=None, gate_reason="panel_frequencies",
                        eaf_orientation="unverified", eaf_orientation_r=None, af_overlap=0,
                        superpop_composition={})
        if phenotype_sd["estimate"] is not None:
            phenotype_sd["estimate"]["method"] = row.get("original_sd_method")
    return {
        "record_schema_version": RECORD_SCHEMA_VERSION,
        "analysis_id": row["analysis_id"],
        "status": "success",
        "fingerprints": fingerprints,
        "diagnostics": scan_diagnostics(row, options, outcome),
        "ancestry": ancestry,
        "phenotype_sd": phenotype_sd,
        "error": None,
        "warnings": [],
        "metrics": _metrics(),
    }


def _metrics() -> dict:
    """Run-dependent metrics, as the real resolver records them.

    They differ on every resolution, so a record resolved again under the same
    fingerprint has different bytes, and a test can tell reuse from re-resolution.
    """
    return {"elapsed_seconds": time.perf_counter_ns() / 1e9, "peak_memory_bytes": os.getpid()}


def atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".tmp_{path.name}"
    with temporary.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(temporary, path)


def main(argv: list[str]) -> int:
    if argv and argv[0] == "resolve-analyses":
        argv = argv[1:]
    options = parse_args(argv)
    manifest_path = Path(str(options["manifest"]))
    records_dir = Path(str(options["records_dir"]))
    records_dir.mkdir(parents=True, exist_ok=True)
    with manifest_path.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh, delimiter="\t"))
    # The real resolver takes no build on trust (opengwasdb#277): the panel's
    # is an explicit flag, and every row declares its own.
    if not options.get("reference_build"):
        raise SystemExit("fake resolver: Missing option '--reference-build'")
    for row in rows:
        if not row.get("source_genome_build"):
            raise SystemExit(
                f"fake resolver: analysis {row.get('analysis_id')!r}: source_genome_build is required"
            )
        capability = row.get("source_reader_capability") or options.get("capability")
        probe = (row.get("source_probe_id") or "").strip()
        if capability == BESD_CAPABILITY and not probe:
            raise SystemExit(
                f"fake resolver: BESD analysis {row.get('analysis_id')!r} has no source_probe_id"
            )
        if capability != BESD_CAPABILITY and probe:
            raise SystemExit(
                f"fake resolver: analysis {row.get('analysis_id')!r} sets source_probe_id, "
                f"which only {BESD_CAPABILITY!r} reads"
            )

    outcomes_path = os.environ.get("FAKE_RESOLVER_OUTCOMES")
    outcomes: dict = {}
    if outcomes_path:
        outcomes = json.loads(Path(outcomes_path).read_text(encoding="utf-8"))
    fail_after = os.environ.get("FAKE_RESOLVER_FAIL_AFTER")
    fail_after_n = int(fail_after) if fail_after else None
    # A test can hold the resolver mid-run: it writes its pid to
    # FAKE_RESOLVER_PAUSE_FILE and waits until that file is removed.
    pause = os.environ.get("FAKE_RESOLVER_PAUSE_FILE")
    if pause:
        Path(pause).write_text(str(os.getpid()), encoding="utf-8")
        while Path(pause).exists():
            time.sleep(0.05)
    # Tests observe what a run actually resolved (as opposed to resumed) here.
    log = os.environ.get("FAKE_RESOLVER_LOG")
    resolved_log = Path(log) if log else None

    analyses = []
    measured: dict[tuple[str, str], list[str]] = {}
    n_success = 0
    n_failed = 0
    n_resumed = 0
    failed_ids: list[str] = []
    written = 0
    for index, row in enumerate(rows):
        analysis_id = row["analysis_id"]
        outcome = {**DEFAULT_OUTCOME, **outcomes.get(analysis_id, {})}
        record = record_for(row, options, outcome)
        record_path = records_dir / f"{analysis_id}.json"
        digest = record["fingerprints"]["fingerprint_digest"]
        resumed = False
        if options["resume"] and record_path.is_file():
            try:
                existing = json.loads(record_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                existing = {}
            if (
                existing.get("status") == "success"
                and existing.get("fingerprints", {}).get("fingerprint_digest") == digest
            ):
                resumed = True
                record = existing
        if not resumed:
            if fail_after_n is not None and written >= fail_after_n:
                print(
                    f"fake resolver: simulated interruption after {written} record(s)",
                    file=sys.stderr,
                )
                return 1
            atomic_write_json(record_path, record)
            written += 1
            if row.get("source_probe_id"):
                measured.setdefault(
                    (row["source_file"], row["source_genome_build"]), []
                ).append(analysis_id)
            if resolved_log is not None:
                with resolved_log.open("a", encoding="utf-8") as fh:
                    fh.write(analysis_id + "\n")
        else:
            n_resumed += 1

        status = record["status"]
        if status == "success":
            n_success += 1
        else:
            n_failed += 1
            failed_ids.append(analysis_id)
        ancestry = record.get("ancestry") or {}
        estimate = (record.get("phenotype_sd") or {}).get("estimate") or {}
        analyses.append(
            {
                "manifest_index": index,
                "analysis_id": analysis_id,
                "record_file": f"{analysis_id}.json",
                "status": status,
                "assigned_ancestry": ancestry.get("assigned_ancestry"),
                "gate_reason": ancestry.get("gate_reason"),
                "original_sd": estimate.get("sd"),
                "original_sd_method": record["fingerprints"]["resolution_config"]["original_sd_method"],
                "error": record.get("error"),
            }
        )

    index_data = {
        "record_schema_version": RECORD_SCHEMA_VERSION,
        "manifest_path": str(manifest_path),
        "records_dir": str(records_dir),
        "opengwasdb_version": TOOL_VERSION,
        "opengwasdb_git_hash": GIT_HASH,
        "n_total": len(rows),
        "n_success": n_success,
        "n_resumed": n_resumed,
        "n_failed": n_failed,
        "failed_analyses": failed_ids,
        "analyses": analyses,
    }
    if measured:
        index_data["source_measurements"] = [
            {
                "measurement_id": fingerprint_digest(
                    {"source_file": prefix, "source_genome_build": build,
                     "source_member_files": besd_member_stats(prefix)}
                ),
                "source_file": prefix,
                "source_genome_build": build,
                "analyses": ids,
                "error": None,
            }
            for (prefix, build), ids in measured.items()
        ]
    atomic_write_json(records_dir / "index.json", index_data)
    print(json.dumps({"n_total": len(rows), "n_success": n_success, "n_failed": n_failed, "n_resumed": n_resumed}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
