"""Acquisition for a region-filtered release: filter, record, then delete the original (#300).

ADR 0036, clarified by #300: a release whose config declares a region policy
(``release_config.region_policy``) is acquired filtered, for scale. Each
downloaded original is filtered to the policy with the shared region filter
(``manifest_generation.region_filter``), which always keeps the QC panel; the
filtered file is what the Acquisition Manifest lists, and its lineage records
the original's location and sha256, the filter tool and the policy's
parameters. The original is deleted only after that row is durably recorded:
a failure to record leaves it in place.

The input is the Acquisition Manifest of the downloaded originals, as a
provider's downloader and manifest writer produce it. Each original's sha256 is
checked against that manifest before it is filtered. An Analysis acquisition
could not download stays an explained absence. A cis policy needs every
Analysis's target span, from the Source Metadata Table.

Re-running resumes, but only a run that is this one: before anything is
skipped, filtered or deleted, the plan and summary beside the manifest must
be the ones the run record binds (both present, both checksums matching), and
every Analysis the output manifest already records must still be a ready
original of this run, filtered from that
original (its location and sha256), to this run's region policy, QC panel
and target, into a filtered file that is still there with its recorded size
and sha256. Any difference refuses the run, naming each Analysis, and deletes
nothing. A recorded Analysis whose original survived an interrupted run then
has that original deleted.

Each filtered file's plan and counts, as the R filter recorded them, go
beside the manifest before its row is recorded: ``<manifest-stem>.sparse-regions.tsv``
and ``<manifest-stem>.filter-summary.tsv`` (:data:`SPARSE_REGIONS_COLUMNS`,
:data:`FILTER_SUMMARY_COLUMNS`). ``<manifest-stem>.meta.yaml``
(``acquisition_manifest.pass_lineage_path``) records the run -- the
originals' manifest, the tool, the policy -- and both files' sha256, under
``evidence``. Freeze checksums it into the inventory's provenance, and a
candidate carries the selected rows of both files into its bundle as
``sidecars/sparse_regions.tsv`` and ``sidecars/filter_summary.tsv``.

An original that was itself lifted from a GRCh37 file (``lifted_originals``) is
filtered like any other. Its filtered file's lineage then names the GRCh37 file
and carries the ``lift``, whose receipt names the lifted file that was read.

``--keep-originals`` filters originals another release still cites, such as
OGS-00007's: they are only read, and the lineage names them where they are
kept.

That lineage is what the release is held to once frozen: preflight and
rendering refuse a frozen acquisition whose files were not filtered to the
release config's policy, QC panel and target spans, or whose evidence is
missing (:func:`region_lineage_problems`, #282 review).

Usage (the release config names the policy, its QC panel and the Source
Metadata Table whose target spans a cis policy reads):
    python3 -m manifest_generation.region_filtered_acquisition \\
        --config <release config> --originals <originals' Acquisition Manifest> \\
        --out-dir <filtered files> --out <Acquisition Manifest> [--workers N] [--keep-originals]
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from multiprocessing import Pool
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml

from manifest_generation import REPO_ROOT, region_filter
from manifest_generation.acquisition_manifest import (
    ACQUISITION_MANIFEST,
    AcquisitionEntry,
    AcquisitionManifest,
    lift_text,
    load_acquisition_manifest,
    pass_lineage_path,
)
from manifest_generation.connector_tsv import listed, write_connector
from manifest_generation.freeze import load_provenance, original_path, recorded_path
from manifest_generation.region_filter import (
    QcPanel,
    RegionFilterError,
    RegionPolicy,
    TargetSpan,
    canonical_association_coverage,
    filter_file,
    load_qc_panel,
)
from manifest_generation.release_config import ReleaseConfig, load_release_config
from manifest_generation.source_metadata_table import SourceMetadataTable, load_source_metadata_table
from manifest_generation.source_inventory import InventoryError, atomic_write, sha256_file
from ogstores import record_files

#: The columns this acquisition writes.
COLUMNS: tuple[str, ...] = (
    "source_analysis_id", "status", "location", "bytes", "sha256", "source_url",
    "sidecar_location", "sidecar_url", "sidecar_bytes", "error",
    "original_location", "original_sha256", "reformat_tool", "region_policy",
)

#: Written only where an original was lifted, so any other manifest keeps its bytes.
LIFT_COLUMN: str = "lift"

TOOL_MODULE: str = "manifest_generation.region_filter"

#: ``filter_summary.tsv``: one row per filtered file, R's counts without its
#: per-run attempt and timing columns, so the same files give the same bytes.
FILTER_SUMMARY_COLUMNS: tuple[str, ...] = (
    "analysis_id", "status", "error", "source_url", "downloaded_bytes", "input_rows",
    "retained_rows", "retained_fraction", "cis_rows", "significant_trans_regions",
    "significant_trans_rows", "suggestive_leads", "qc_panel_rows", "output_file",
    "output_bytes", "checksum_algorithm", "checksum",
)

#: ``sparse_regions.tsv``: one row per region a filtered file kept, R's columns.
SPARSE_REGIONS_COLUMNS: tuple[str, ...] = (
    "analysis_id", "region_id", "region_kind", "chromosome", "start", "end",
    "source_genome_build", "target_id", "target_label", "lead_variant_id",
    "pvalue_threshold", "n_variants_retained", "region_policy_id",
)

#: ``region_id`` is ``<analysis_id>__<tag>__<nnn>``, numbered per kind, as R named it.
_REGION_TAGS: Mapping[str, str] = {
    "cis": "cis", "significant_trans": "sig_trans", "suggestive_trans": "suggestive",
    "qc_panel": "qc_panel",
}


def filter_summary_path(manifest_path: Path) -> Path:
    """``<manifest-stem>.filter-summary.tsv``, beside the Acquisition Manifest."""
    return _beside(manifest_path, "filter-summary.tsv")


def sparse_regions_path(manifest_path: Path) -> Path:
    """``<manifest-stem>.sparse-regions.tsv``, beside the Acquisition Manifest."""
    return _beside(manifest_path, "sparse-regions.tsv")


def _beside(manifest_path: Path, suffix: str) -> Path:
    manifest_path = record_files.plain(manifest_path)
    return manifest_path.with_name(f"{manifest_path.name.removesuffix('.tsv')}.{suffix}")


class RegionFilteredAcquisitionError(InventoryError):
    """A region-filtered acquisition could not filter or record a file."""


def filter_tool() -> str:
    """The filter's identity in lineage: its module and the sha256 of its source."""
    return f"{TOOL_MODULE} sha256:{sha256_file(Path(region_filter.__file__))}"


def policy_record(policy: RegionPolicy, qc_panel: QcPanel, target: TargetSpan | None) -> dict[str, Any]:
    """The region-policy parameters one filtered file's lineage records."""
    record: dict[str, Any] = {
        "region_policy_id": policy.region_policy_id,
        "association_coverage": policy.association_coverage,
        "trans_flank_bp": policy.trans_flank_bp,
        "significant_p": policy.significant_p,
        "suggestive_p": policy.suggestive_p,
        "suggestive_lead_min_distance_bp": policy.suggestive_lead_min_distance_bp,
        "qc_panel": {"resource_id": qc_panel.resource_id, "sha256": qc_panel.sha256},
    }
    # Only when declared, so a policy without them records as it always has.
    if policy.suggestive_flank_bp is not None:
        record["suggestive_flank_bp"] = policy.suggestive_flank_bp
        record["suggestive_min_maf"] = policy.suggestive_min_maf
    if policy.association_coverage == "cis_and_signals":
        record["cis_flank_bp"] = policy.cis_flank_bp
        if target is not None:
            record["target"] = {"chromosome": target.chromosome, "start": target.start, "end": target.end}
        if policy.untargeted_keep_signals:
            record["untargeted_keep_signals"] = True
    return record


def acquire_region_filtered(
    originals: AcquisitionManifest,
    *,
    policy: RegionPolicy,
    qc_panel: QcPanel,
    targets: Mapping[str, TargetSpan],
    out_dir: Path,
    manifest_path: Path,
    workers: int = 1,
    source_genome_builds: Mapping[str, str] | None = None,
    keep_originals: bool = False,
) -> AcquisitionManifest:
    """Filter every ready original into ``out_dir``, recording each before deleting its original.

    ``source_genome_builds`` gives each Analysis's build for its plan's rows.
    ``keep_originals`` only reads the originals and never deletes them: for
    originals a built release still cites, such as OGS-00007's (#300), so the
    lineage names where they are kept.
    """
    builds = dict(source_genome_builds or {})
    out_dir, manifest_path = Path(out_dir), record_files.plain(manifest_path)
    ready = [entry for entry in originals.entries if entry.ready]
    if policy.association_coverage == "cis_and_signals" and not policy.untargeted_keep_signals:
        untargeted = [entry.source_analysis_id for entry in ready if entry.source_analysis_id not in targets]
        if untargeted:
            raise RegionFilteredAcquisitionError(
                f"region policy {policy.region_policy_id} keeps a cis flank, but "
                f"{len(untargeted)} Analysis/Analyses have no target span in the Source Metadata "
                f"Table: {', '.join(untargeted[:10])}"
            )

    rows: dict[str, dict[str, str]] = {
        entry.source_analysis_id: _carried(entry) for entry in originals.entries if not entry.ready
    }
    summaries: dict[str, dict[str, str]] = {}
    regions: dict[str, list[dict[str, str]]] = {}
    if record_files.stored(manifest_path).is_file():
        recorded = load_acquisition_manifest(manifest_path)
        resumed = {
            entry.source_analysis_id: dict(row)
            for entry, row in zip(recorded.entries, recorded.rows)
            if entry.lineage is not None
        }
        # The plan and summary a recorded row was written with must be the
        # ones its run record bound, before anything reads them.
        problems = _evidence_problems(manifest_path) if resumed else []
        if problems:
            raise RegionFilteredAcquisitionError(
                f"cannot resume the acquisition of {', '.join(resumed)} recorded in {manifest_path}; "
                "nothing was deleted:\n  - " + "\n  - ".join(problems)
            )
        for row in _read_tsv(filter_summary_path(manifest_path)):
            summaries[row["analysis_id"]] = row
        for row in _read_tsv(sparse_regions_path(manifest_path)):
            regions.setdefault(row["analysis_id"], []).append(row)
        by_id = {entry.source_analysis_id: entry for entry in ready}
        problems = [
            f"{analysis_id}: {problem}"
            for analysis_id, row in resumed.items()
            for problem in _resume_problems(
                by_id.get(analysis_id), row,
                policy_record(policy, qc_panel, targets.get(analysis_id)),
            ) + ([] if analysis_id in summaries else [
                f"no row in {filter_summary_path(manifest_path)} records its filtering"
            ])
        ]
        if problems:
            raise RegionFilteredAcquisitionError(
                f"cannot resume the acquisition recorded in {manifest_path}; nothing was deleted:\n  - "
                + "\n  - ".join(problems)
            )
        rows.update(resumed)
        # Every recorded Analysis is this run's: an original an interrupted run
        # left behind may now go.
        for analysis_id in resumed if not keep_originals else ():
            Path(by_id[analysis_id].location).unlink(missing_ok=True)

    tool = filter_tool()
    out_dir.mkdir(parents=True, exist_ok=True)
    tasks = [
        (entry, out_dir / f"{entry.source_analysis_id}.filtered.tsv.gz", policy, qc_panel,
         targets.get(entry.source_analysis_id))
        for entry in ready
        if entry.source_analysis_id not in rows
    ]
    order = [entry.source_analysis_id for entry in originals.entries]

    def record(entry: AcquisitionEntry, filtered: Path, original_sha256: str, summary) -> None:
        analysis_id = entry.source_analysis_id
        filtered_sha256 = sha256_file(filtered)
        summaries[analysis_id] = _summary_row(entry, filtered, filtered_sha256, summary)
        regions[analysis_id] = _region_rows(
            analysis_id, summary, policy, targets.get(analysis_id), builds.get(analysis_id, "")
        )
        # The plan and counts, and the run record that binds them, first: a
        # recorded row is always covered by a run record its evidence matches.
        evidence = _write_evidence(manifest_path, order, summaries, regions)
        _write_run_record(manifest_path, originals, tool, policy, qc_panel, evidence)
        rows[entry.source_analysis_id] = {
            **_carried(entry),
            "status": "ok",
            "location": str(filtered),
            "bytes": str(filtered.stat().st_size),
            "sha256": filtered_sha256,
            "error": "",
            **_origin(entry),
            "reformat_tool": tool,
            "region_policy": json.dumps(
                policy_record(policy, qc_panel, targets.get(entry.source_analysis_id)),
                sort_keys=True, separators=(",", ":"),
            ),
        }
        _write_durably(manifest_path, [rows[analysis_id] for analysis_id in order if analysis_id in rows])
        # Recorded and synced: only now may the original go.
        if not keep_originals:
            Path(entry.location).unlink()

    if workers > 1 and len(tasks) > 1:
        with Pool(min(workers, len(tasks))) as pool:
            for result in pool.imap_unordered(_filter_one, tasks):
                record(*result)
    else:
        for task in tasks:
            record(*_filter_one(task))
    if not rows:
        raise RegionFilteredAcquisitionError("the originals' Acquisition Manifest has no rows to acquire")
    _write_durably(manifest_path, [rows[analysis_id] for analysis_id in order if analysis_id in rows])
    # A resume with nothing left to filter keeps the tool its run record names, which did
    # the filtering, and the whole record if the originals are the same: a freeze may bind it.
    run = pass_lineage_path(manifest_path)
    bound = yaml.safe_load(run.read_text(encoding="utf-8")) or {} if run.is_file() else {}
    if summaries and (tasks or (bound.get("originals") or {}).get("sha256") != originals.sha256):
        evidence = _write_evidence(manifest_path, order, summaries, regions)
        _write_run_record(
            manifest_path, originals, tool if tasks else bound.get("filter_tool", tool), policy, qc_panel, evidence
        )
    return load_acquisition_manifest(manifest_path)


def _summary_row(entry: AcquisitionEntry, filtered: Path, sha256: str, summary) -> dict[str, str]:
    counts = summary.counts()
    return {
        "analysis_id": entry.source_analysis_id,
        "status": "ok",
        "error": "",
        "source_url": entry.source_url,
        "downloaded_bytes": "" if entry.bytes is None else str(entry.bytes),
        **{name: str(value) for name, value in counts.items()},
        # R's round(retained / input, 6), written as fwrite writes a double.
        "retained_fraction": format(round(counts["retained_rows"] / counts["input_rows"], 6), ".15g")
        if counts["input_rows"] else "",
        "output_file": str(filtered),
        "output_bytes": str(filtered.stat().st_size),
        "checksum_algorithm": "sha256",
        "checksum": sha256,
    }


def _region_rows(
    analysis_id: str, summary, policy: RegionPolicy, target: TargetSpan | None, build: str
) -> list[dict[str, str]]:
    rows, numbered = [], {}
    for region in summary.regions:
        numbered[region.kind] = numbered.get(region.kind, 0) + 1
        threshold = {"significant_trans": policy.significant_p, "suggestive_trans": policy.suggestive_p}
        rows.append({
            "analysis_id": analysis_id,
            "region_id": f"{analysis_id}__{_REGION_TAGS[region.kind]}__{numbered[region.kind]:03d}",
            "region_kind": region.kind,
            "chromosome": region.chromosome,
            "start": str(region.start),
            "end": str(region.end),
            "source_genome_build": build,
            "target_id": target.gene_id if region.kind == "cis" and target else "",
            "target_label": target.symbol if region.kind == "cis" and target else "",
            "lead_variant_id": region.lead_variant_id,
            # as.character() of the threshold, as R wrote it.
            "pvalue_threshold": format(threshold[region.kind], ".15g") if region.kind in threshold else "",
            "n_variants_retained": str(region.n_variants_retained),
            "region_policy_id": policy.region_policy_id,
        })
    return rows


def _write_evidence(
    manifest_path: Path,
    order: Sequence[str],
    summaries: Mapping[str, Mapping[str, str]],
    regions: Mapping[str, Sequence[Mapping[str, str]]],
) -> dict[str, dict[str, str]]:
    """Write the plan and counts beside the manifest, synced; return their identity for the run record."""
    written = {}
    for name, path, columns, rows in (
        ("filter_summary", filter_summary_path(manifest_path), FILTER_SUMMARY_COLUMNS,
         [summaries[a] for a in order if a in summaries]),
        ("sparse_regions", sparse_regions_path(manifest_path), SPARSE_REGIONS_COLUMNS,
         [row for a in order for row in regions.get(a, ())]),
    ):
        text = "\t".join(columns) + "\n" + "".join(
            "\t".join(row[column] for column in columns) + "\n" for row in rows
        )
        record_files.write_text(path, text)
        _sync(path)
        written[name] = {"path": recorded_path(path), "sha256": record_files.sha256(path)}
    return written


def _read_tsv(path: Path) -> list[dict[str, str]]:
    if not record_files.stored(path).is_file():
        return []
    with record_files.open_text(path) as fh:
        return list(csv.DictReader(fh, delimiter="\t"))


def _origin(entry: AcquisitionEntry) -> dict[str, str]:
    """The lineage cells that name what ``entry``'s file came from: the file itself, or what it was lifted from."""
    if entry.lineage is None or entry.lineage.lift is None:
        return {"original_location": entry.location, "original_sha256": entry.sha256}
    return {
        "original_location": entry.lineage.original_location,
        "original_sha256": entry.lineage.original_sha256,
        LIFT_COLUMN: lift_text(entry.lineage.lift),
    }


def _filter_one(task):
    entry, destination, policy, qc_panel, target = task
    original = Path(entry.location)
    original_sha256 = sha256_file(original)
    if original_sha256 != entry.sha256:
        raise RegionFilteredAcquisitionError(
            f"{entry.source_analysis_id}: original {original} has sha256 {original_sha256}, not the "
            f"{entry.sha256} its Acquisition Manifest recorded; it was not filtered or deleted"
        )
    try:
        summary = filter_file(original, destination, policy, qc_panel, target=target)
    except RegionFilterError as exc:
        raise RegionFilteredAcquisitionError(f"{entry.source_analysis_id}: {exc}") from exc
    return entry, destination, original_sha256, summary


def _carried(entry: AcquisitionEntry) -> dict[str, str]:
    """The originals' row facts a filtered row keeps: identity, provenance and sidecar."""
    return {
        "source_analysis_id": entry.source_analysis_id,
        "status": entry.status,
        "source_url": entry.source_url,
        "sidecar_location": entry.sidecar_location,
        "sidecar_url": entry.sidecar_url,
        "sidecar_bytes": "" if entry.sidecar_bytes is None else str(entry.sidecar_bytes),
        "error": entry.error,
    }


def _evidence_problems(manifest_path: Path) -> list[str]:
    """Why the plan and summary beside ``manifest_path`` are not the ones its run record binds."""
    run = pass_lineage_path(manifest_path)
    if not run.is_file():
        return [f"its run record {run} is missing"]
    evidence = (yaml.safe_load(run.read_text(encoding="utf-8")) or {}).get("evidence") or {}
    problems = []
    for name, path in (("filter_summary", filter_summary_path(manifest_path)),
                       ("sparse_regions", sparse_regions_path(manifest_path))):
        bound = evidence.get(name)
        if bound is None:
            problems.append(f"its run record {run} binds no {name}")
        elif not record_files.stored(path).is_file():
            problems.append(f"{path.name}, which its run record binds, is missing")
        elif (actual := record_files.sha256(path)) != bound.get("sha256"):
            problems.append(
                f"{path.name} has sha256 {actual}, not the {bound.get('sha256')} its run "
                f"record {run} binds"
            )
    return problems


def _resume_problems(
    entry: AcquisitionEntry | None, row: Mapping[str, str], expected_policy: Mapping[str, Any]
) -> list[str]:
    """Why an Analysis an earlier run recorded is not this run's, if it is not."""
    if entry is None:
        return ["recorded, but not a ready original in this run's originals' Acquisition Manifest"]
    problems = []
    filtered = Path(row["location"])
    if not filtered.is_file():
        problems.append(f"its recorded filtered file {filtered} is missing")
    elif str(filtered.stat().st_size) != row["bytes"] or sha256_file(filtered) != row["sha256"]:
        problems.append(f"its filtered file {filtered} is not the size and sha256 recorded")
    origin = {LIFT_COLUMN: "", **_origin(entry)}
    if any((row.get(column) or "") != value for column, value in origin.items()):
        lifted = " by another lift" if (row.get(LIFT_COLUMN) or "") != origin[LIFT_COLUMN] else ""
        problems.append(
            f"it was filtered from {row.get('original_location')} (sha256 {row.get('original_sha256')}){lifted}, "
            f"not this run's original {origin['original_location']} (sha256 {origin['original_sha256']})"
        )
    original = Path(entry.location)
    if original.is_file() and sha256_file(original) != entry.sha256:
        problems.append(f"its original {original} no longer has sha256 {entry.sha256}")
    elif original.is_file() and entry.lineage is not None and entry.lineage.lift is not None:
        problems.extend(_lifted_file_problems(entry))
    recorded_policy = json.loads(row["region_policy"]) if row.get("region_policy") else {}
    differing = policy_differences(recorded_policy, expected_policy)
    if differing:
        problems.append("it was filtered to another region policy: " + "; ".join(differing))
    return problems


def _lifted_file_problems(entry: AcquisitionEntry) -> list[str]:
    """Why the lifted file now at ``entry``'s location is not the output of the conversion its lineage names.

    The lineage names the GRCh37 file and the conversion receipt, not the lifted file itself, so a
    resume reads the receipt beside the file before it may delete the file.
    """
    lifted = Path(entry.location)
    receipt = lifted.with_name(lifted.name.removesuffix(".h.tsv.gz") + ".conversion.json")
    if not receipt.is_file() or sha256_file(receipt) != entry.lineage.lift["receipt_sha256"]:
        return [f"the conversion receipt its lineage names is not beside its lifted file {lifted}"]
    record = json.loads(receipt.read_text(encoding="utf-8"))
    recorded = Path(record.get("output_file") or "")
    if record.get("output_sha256") != entry.sha256 or recorded.resolve() != lifted.resolve():
        return [f"its lifted file {lifted} is not the output {receipt} records"]
    return []


def policy_differences(recorded: Mapping[str, Any], expected: Mapping[str, Any]) -> list[str]:
    """Each key a recorded region policy has another value for, as ``<key> <recorded>, not <expected>``.

    ``association_coverage`` is compared in the current vocabulary (#341): a
    frozen record that says the retired ``cis_plus_signals`` is the config's
    ``cis_and_signals``, because a frozen manifest is evidence no rename may
    rewrite. Every other key is compared exactly as recorded.
    """
    def same(key: str) -> bool:
        if key == "association_coverage":
            return (
                canonical_association_coverage(recorded.get(key))
                == canonical_association_coverage(expected.get(key))
            )
        return recorded.get(key) == expected.get(key)

    return [
        f"{key} {recorded.get(key)!r}, not {expected.get(key)!r}"
        for key in sorted(set(recorded) | set(expected))
        if not same(key)
    ]


def _write_durably(path: Path, rows: Sequence[Mapping[str, str]]) -> None:
    """Write the manifest and sync it and its directory, so a recorded row survives a crash."""
    columns = COLUMNS + ((LIFT_COLUMN,) if any(row.get(LIFT_COLUMN) for row in rows) else ())
    write_connector(path, ACQUISITION_MANIFEST, columns, rows)
    _sync(path)


def _sync(path: Path) -> None:
    with record_files.stored(path).open("rb") as fh:
        os.fsync(fh.fileno())
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _write_run_record(
    manifest_path: Path,
    originals: AcquisitionManifest,
    tool: str,
    policy: RegionPolicy,
    qc_panel: QcPanel,
    evidence: Mapping[str, Mapping[str, str]],
) -> None:
    document = {
        "acquisition_manifest": recorded_path(manifest_path),
        "written_by": "manifest_generation.region_filtered_acquisition",
        "originals": {"path": recorded_path(originals.path), "sha256": originals.sha256},
        "filter_tool": tool,
        "region_policy": policy_record(policy, qc_panel, None),
        "evidence": {name: dict(entry) for name, entry in evidence.items()},
    }
    atomic_write(
        pass_lineage_path(manifest_path),
        yaml.safe_dump(document, sort_keys=False, default_flow_style=False, width=100),
    )
    _sync(pass_lineage_path(manifest_path))


def target_spans(config: ReleaseConfig) -> dict[str, TargetSpan]:
    """Each Analysis's target span from the Source Metadata Table the release config names."""
    if config.connectors is None:
        raise RegionFilteredAcquisitionError(
            f"{config.path}: a cis region policy reads target spans from the Source Metadata "
            "Table, and source_collection.connectors names none"
        )
    return table_target_spans(load_source_metadata_table(config.connectors.source_metadata_table))


def table_target_spans(table: SourceMetadataTable) -> dict[str, TargetSpan]:
    """Each Analysis's target span in a Source Metadata Table, the original or the frozen one."""
    return {
        row["source_analysis_id"]: TargetSpan(
            row["target_chromosome"], int(row["target_start"]), int(row["target_end"]),
            gene_id=row.get("target_ensembl_gene_id", ""), symbol=row.get("target_symbol", ""),
        )
        for row in table.rows
        if row.get("target_chromosome")
    }


def source_genome_builds(config: ReleaseConfig) -> dict[str, str]:
    """Each Analysis's source build: the Source Metadata Table's, else the release default."""
    default = config.defaults.get("source_genome_build", "")
    if config.connectors is None:
        return {}
    table = load_source_metadata_table(config.connectors.source_metadata_table)
    return {row["source_analysis_id"]: row.get("source_genome_build") or default for row in table.rows}


# ---------------------------------------------------------------------------
# A frozen acquisition against its release's region policy (#282 review)
# ---------------------------------------------------------------------------

#: The evidence a region-filtered acquisition's run record binds, under ``evidence``.
EVIDENCE: tuple[str, ...] = ("filter_summary", "sparse_regions")


def frozen_pass_lineage(provenance_path: Path) -> dict[str, Any]:
    """The acquisition's run record as the frozen snapshot binds it, or ``{}`` where it binds none."""
    try:
        lineage = load_provenance(provenance_path)["acquisition_manifest"]["original"]["pass_lineage"]
    except (KeyError, TypeError) as exc:
        raise RegionFilteredAcquisitionError(
            f"{provenance_path} records no acquisition pass lineage: {exc}"
        ) from exc
    if lineage is None:
        return {}
    return yaml.safe_load(_bound_text(lineage["path"], lineage["sha256"], provenance_path)) or {}


def frozen_evidence(provenance_path: Path) -> dict[str, tuple[str, str]]:
    """What acquisition recorded about its filtering, as a frozen snapshot binds it: ``name -> (path, text)``.

    Freeze checksums the acquisition's run record into the provenance as its
    pass lineage, and the run record checksums each evidence file. Both are
    checked, and a file gone or changed since is refused by name. No pass
    lineage, or one without ``evidence``, binds none.
    """
    bound = frozen_pass_lineage(provenance_path).get("evidence") or {}
    return {
        name: (bound[name]["path"], _bound_text(bound[name]["path"], bound[name]["sha256"], provenance_path))
        for name in EVIDENCE
        if name in bound
    }


def _bound_text(recorded: str, sha256: str, provenance_path: Path) -> str:
    """The text of a file the frozen snapshot binds, refused unless it still has that sha256."""
    path = original_path(recorded)
    if not record_files.stored(path).is_file():
        raise RegionFilteredAcquisitionError(f"{path}, which {provenance_path} binds, is not on this host")
    actual = record_files.sha256(path)
    if actual != sha256:
        raise RegionFilteredAcquisitionError(
            f"{path} has sha256 {actual}, but {provenance_path} binds {sha256}: it changed after the freeze"
        )
    return record_files.read_text(path)


def region_lineage_problems(
    config: ReleaseConfig,
    table: SourceMetadataTable,
    manifest: AcquisitionManifest,
    evidence: Mapping[str, tuple[str, str]],
) -> list[str]:
    """Why a frozen acquisition is not filtered to ``config``'s region policy, if it is not (#282 review).

    ``table`` and ``manifest`` are the connectors frozen with the inventory and
    ``evidence`` what its pass lineage binds (:func:`frozen_evidence`). ADR 0036
    (clarified by #300) filters a release's files to *its* policy, so every ready
    row must record, as its lineage's ``region_policy``, the config's policy, its
    QC panel's identity as the panel is now, and for a cis policy the target
    span the frozen Source Metadata Table gives; and the plan and the summary
    must be bound, the summary covering every ready Analysis. A changed flank,
    threshold, panel or target therefore refuses the files filtered under the
    old one: they hold only the rows that policy kept. A config with no policy
    refuses region-filtered files and their evidence for the same reason.
    """
    ready = [entry for entry in manifest.entries if entry.ready]
    policy = config.region_policy
    if policy is None:
        filtered = [
            entry.source_analysis_id
            for entry in ready
            if entry.lineage is not None and entry.lineage.region_policy is not None
        ]
        problems = []
        if filtered:
            problems.append(
                f"{len(filtered)} ready Analysis/Analyses were acquired region-filtered, but "
                f"{config.path} declares no region_policy: {listed(filtered)}"
            )
        if evidence:
            problems.append(
                f"acquisition recorded region-filtering evidence ({', '.join(evidence)}), but "
                f"{config.path} declares no region_policy"
            )
        return problems

    resource = config.reference_resources[config.qc_panel_resource_id]
    try:
        qc_panel = load_qc_panel(Path(resource.location), resource.resource_id)
    except (OSError, RegionFilterError) as exc:
        return [
            f"the frozen files cannot be checked against region policy {policy.region_policy_id}: "
            f"its QC panel {resource.resource_id!r} cannot be read: {exc}"
        ]
    cis = policy.association_coverage == "cis_and_signals"
    targets = table_target_spans(table) if cis else {}
    differing: dict[str, list[str]] = {}
    for entry in ready:
        analysis_id = entry.source_analysis_id
        recorded = entry.lineage.region_policy if entry.lineage is not None else None
        if recorded is None:
            difference = "no region-filtered lineage"
        elif cis and analysis_id not in targets and not policy.untargeted_keep_signals:
            difference = "no target span in the frozen Source Metadata Table"
        else:
            expected = policy_record(policy, qc_panel, targets.get(analysis_id))
            difference = "; ".join(policy_differences(recorded, expected))
        if difference:
            differing.setdefault(difference, []).append(analysis_id)
    problems = [
        f"{len(ids)} ready Analysis/Analyses were not filtered to region policy "
        f"{policy.region_policy_id} ({difference}): {listed(ids)}"
        for difference, ids in differing.items()
    ]

    for name in EVIDENCE:
        if name not in evidence:
            problems.append(
                f"acquisition bound no {name} for region policy {policy.region_policy_id}: the "
                "frozen snapshot's pass lineage names none, so the release cannot carry it"
            )
    if "filter_summary" in evidence:
        path, text = evidence["filter_summary"]
        summarised = {line.split("\t", 1)[0] for line in text.splitlines()[1:]}
        unsummarised = [entry.source_analysis_id for entry in ready if entry.source_analysis_id not in summarised]
        if unsummarised:
            problems.append(
                f"acquisition's filter summary {path} records no filtering of {len(unsummarised)} "
                f"ready Analysis/Analyses: {listed(unsummarised)}"
            )
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", required=True, type=Path, help="the release config naming the region policy")
    parser.add_argument("--originals", required=True, type=Path,
                        help="the Acquisition Manifest of the downloaded originals")
    parser.add_argument("--out-dir", required=True, type=Path, help="where the filtered files go")
    parser.add_argument("--out", required=True, type=Path, help="the Acquisition Manifest to write")
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--keep-originals", action="store_true",
                        help="only read the originals: another release still cites them")
    args = parser.parse_args(argv)
    try:
        config = load_release_config(args.config, REPO_ROOT)
        if config.region_policy is None:
            raise RegionFilteredAcquisitionError(f"{args.config} declares no region_policy")
        resource = config.reference_resources[config.qc_panel_resource_id]
        manifest = acquire_region_filtered(
            load_acquisition_manifest(args.originals),
            policy=config.region_policy,
            qc_panel=load_qc_panel(Path(resource.location), resource.resource_id),
            targets=target_spans(config) if config.region_policy.cis_flank_bp is not None else {},
            out_dir=args.out_dir,
            manifest_path=args.out,
            workers=args.workers,
            source_genome_builds=source_genome_builds(config),
            keep_originals=args.keep_originals,
        )
    except (InventoryError, RegionFilterError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Acquisition Manifest {args.out}: {manifest.readiness_counts}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
