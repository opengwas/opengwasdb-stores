#!/usr/bin/env python3
"""Write the GWAS Catalog Acquisition Manifest from the EBI download passes (#283, ADR 0036).

The GWAS Catalog downloader (``download_ebi_gwas_catalog_eur_hybrid.py``)
writes one status manifest per acquisition pass: a base pass, a retry of its
transient failures, a rescue through EBI's harmonised index. Overlaying them is
acquisition's business, so it happens here, once, with the rule the
candidate-table freeze applied: passes are given
earliest first, a later pass is authoritative for every ``analysis_id`` it
covers, and a later pass may not turn a ready Analysis into a non-ready one.

The result is one canonical Acquisition Manifest (``acquisition_manifest``):
per Analysis, its harmonised data file (``location``, ``bytes``, ``sha256``,
``source_url``), its ``-meta.yaml`` (the sidecar columns), its readiness
``status`` and ``error``. The download manifests' study columns
(``publication_pmid``, ``trait``, ``study_design``, ``sample_size``) are intent,
not availability, and are left to the Source Metadata Table; ``seconds`` is
per-run timing and is dropped. A sidecar ``<out-stem>.meta.yaml`` records each
pass's path, sha256, size, row count, readiness counts and overrides, so the
manifest traces back to the passes it was written from.

Usage:
    python3 -m manifest_generation.providers.gwas_catalog.write_acquisition_manifest \\
        --config resources/generators/gwas-catalog-eur-hybrid/config-full.yaml --out <manifest.tsv>
    python3 -m manifest_generation.providers.gwas_catalog.write_acquisition_manifest \\
        --pass base=<manifest.tsv> --pass retry_transient=<manifest.tsv> \\
        [--retire <acquisition-retirements.tsv>] [--splice-list <splice-list.tsv> [--workers N]]
        --out <manifest.tsv>

``--splice-list`` names OGS-00011's splice list (#647): each GWAS Catalog study in the splice
(``set`` ``ebi``, ``status`` ``in``) is read from the file in its ``source_file``, which is the
download, a panel-filled copy of it (``panel_frequency``, #640) or a repair of either. Its row is
pointed at that file, and the records beside it are followed back to the download this manifest
keeps (``file_lineage``, the rule the legacy collection's writer follows too): a panel-filled
file's lineage is the download, a repaired copy's the file it was repaired from. Each listed file
is hashed and must be the bytes its record names; a file no record explains, or one made from
bytes a later pass replaced, refuses the whole manifest. ``eaf_source`` and the MAF floor are not
written here: generation reads them from the ``<id>.frequency.json`` beside the file read
(``candidate_workflow.analysis_panel_fill``). ``--repairs`` may be given beside it, for the repaired
copies of published studies an Increment replaces, which the splice list does not name; a study
both name must be named at the same file.

``--retire`` names a reviewed table of candidates that ``ebi-studies.r``'s
refreshed candidate table no longer lists (#491): the freeze refuses an
Acquisition Manifest entry no Analysis claims, and an overlay can only add or
replace rows, never remove one.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml

from manifest_generation import file_lineage
from manifest_generation.acquisition_manifest import (
    ACQUISITION_MANIFEST,
    REPAIR_PARAMETERS,
    load_acquisition_manifest,
    pass_lineage_path,
    repair_parameters_text,
)
from manifest_generation.connector_tsv import write_connector
from manifest_generation.source_inventory import (
    KNOWN_READINESS_STATUSES,
    READY_STATUSES,
    InventoryError,
    PreflightConfigError,
    atomic_write,
    counts,
    duplicate_values,
    read_tsv,
    sha256_file,
)
from ogstores import record_files

#: Download-manifest column -> canonical Acquisition Manifest column.
COLUMN_MAP: tuple[tuple[str, str], ...] = (
    ("analysis_id", "source_analysis_id"),
    ("status", "status"),
    ("data_file", "location"),
    ("data_bytes", "bytes"),
    ("sha256", "sha256"),
    ("data_url", "source_url"),
    ("yaml_file", "sidecar_location"),
    ("yaml_url", "sidecar_url"),
    ("yaml_bytes", "sidecar_bytes"),
    ("error", "error"),
)

#: The download-pass columns this writer reads. ``seconds`` is deliberately
#: not among them: it is per-run download timing, not a release fact, and
#: carrying it would make the frozen inventory depend on how fast the mirror was.
ACQUISITION_MANIFEST_COLUMNS: tuple[str, ...] = (
    "analysis_id",
    "publication_pmid",
    "trait",
    "study_design",
    "sample_size",
    "status",
    "data_url",
    "yaml_url",
    "data_file",
    "yaml_file",
    "data_bytes",
    "yaml_bytes",
    "sha256",
    "error",
)


@dataclass(frozen=True)
class AcquisitionPass:
    """One acquisition pass a freeze overlays, and the role it plays in the merge.

    A release declares its passes as an ordered sequence, earliest first. Order is
    the whole precedence rule: for an ``analysis_id`` two passes both cover, the
    later pass wins.
    """

    role: str
    path: Path




def read_acquisition_pass(path: Path) -> list[dict[str, str]]:
    """Read one acquisition status manifest, failing on duplicate or unknown rows.

    Duplicate ``analysis_id`` inside a single manifest is a defect in that
    manifest: the merge rule (a later manifest overrides an earlier one) cannot
    resolve two rows that claim the same identity in the same pass.
    """
    rows = read_tsv(path, ACQUISITION_MANIFEST_COLUMNS, "acquisition manifest")
    duplicates = duplicate_values(row["analysis_id"] for row in rows)
    if duplicates:
        raise InventoryError(
            f"acquisition manifest {path} has duplicate analysis_id: {', '.join(duplicates)}"
        )
    unknown = sorted({row["status"] for row in rows} - KNOWN_READINESS_STATUSES)
    if unknown:
        raise InventoryError(
            f"acquisition manifest {path} has unknown readiness status: {', '.join(unknown)}"
        )
    return rows


def merge_acquisition_manifests(
    passes: Sequence[tuple[str, Sequence[Mapping[str, str]]]],
) -> tuple[list[dict[str, str]], dict[str, int]]:
    """Overlay ordered acquisition passes; return ``(merged, overrides_by_role)``.

    ``passes`` is ``(role, rows)`` in precedence order, earliest first — the order
    the release config declares. Each later pass is the later observation of the
    same upstream file, so it wins for every ``analysis_id`` it covers. Every row
    a pass overrides is counted against that pass's role, so how much each pass
    moved the frozen snapshot stays visible in the provenance.
    """
    merged: dict[str, dict[str, str]] = {}
    overrides_by_role: dict[str, int] = {}
    for role, rows in passes:
        overridden = 0
        for row in rows:
            analysis_id = row["analysis_id"]
            if analysis_id in merged:
                overridden += 1
            merged[analysis_id] = dict(row)
        overrides_by_role[role] = overrides_by_role.get(role, 0) + overridden
    return [merged[key] for key in sorted(merged)], overrides_by_role


def reject_ready_regressions(
    passes: Sequence[tuple[str, Sequence[Mapping[str, str]]]],
    merged: Mapping[str, Mapping[str, str]],
) -> None:
    """Fail when a later pass turns a ready Analysis into a non-ready one.

    Overlaying later passes is safe because a later pass is the later observation
    of the same upstream file — but "later" is not a licence to discard a verified
    source file. A pass that regressed an already-ready row would silently drop a
    release member, so this is an error rather than a precedence rule (issue #151).
    """
    ready_status: dict[str, str] = {}
    last_writer: dict[str, str] = {}
    for role, rows in passes:
        for row in rows:
            analysis_id = row["analysis_id"]
            last_writer[analysis_id] = role
            if row["status"] in READY_STATUSES:
                ready_status.setdefault(analysis_id, row["status"])
    regressions = [
        (analysis_id, status, merged[analysis_id]["status"], last_writer[analysis_id])
        for analysis_id, status in sorted(ready_status.items())
        if merged[analysis_id]["status"] not in READY_STATUSES
    ]
    if not regressions:
        return
    detail = "; ".join(
        f"{analysis_id} ({status} -> {merged_status} by {role})"
        for analysis_id, status, merged_status, role in regressions[:10]
    )
    raise InventoryError(
        f"{len(regressions)} Analysis(es) were ready in an earlier acquisition pass but a later "
        f"pass recorded them as non-ready: {detail}"
    )



def parse_freeze_inputs(raw: Any, path: Path) -> tuple[AcquisitionPass, ...]:
    """Parse the ordered acquisition passes, where list order is the precedence rule.

    The config lists passes earliest first, so the order in the file is the merge
    order rather than a mapping's incidental key order. A duplicate role would make
    two passes indistinguishable in the provenance, so it is rejected here.
    """
    where = f"{path}:source.inventory.freeze_inputs"
    if not isinstance(raw, list) or not raw:
        raise PreflightConfigError(
            f"{where} must be a non-empty ordered list of {{role, path}} entries, earliest pass first"
        )
    passes: list[AcquisitionPass] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            raise PreflightConfigError(f"{where}[{index}] is not a mapping with 'role' and 'path'")
        role = str(entry.get("role") or "").strip()
        value = str(entry.get("path") or "").strip()
        if not role or not value:
            raise PreflightConfigError(
                f"{where}[{index}] needs a non-empty 'role' and 'path'"
            )
        if role in seen:
            raise PreflightConfigError(f"{where} declares role {role!r} twice")
        seen.add(role)
        passes.append(AcquisitionPass(role=role, path=Path(value)))
    return tuple(passes)


def parse_pass_arguments(values: Sequence[str], *, flag: str) -> tuple[AcquisitionPass, ...]:
    """Parse repeated ``ROLE=PATH`` command-line values into ordered acquisition passes.

    ``flag`` is the option the values came from, so an error names what the
    operator typed. Order is the precedence rule, exactly as in a config's
    ``freeze_inputs``; a role given twice is refused.
    """
    passes: list[AcquisitionPass] = []
    seen: set[str] = set()
    for value in values:
        role, separator, path_value = value.partition("=")
        role = role.strip()
        path_value = path_value.strip()
        if not separator or not role or not path_value:
            raise PreflightConfigError(f"{flag} expects ROLE=PATH, got {value!r}")
        if role in seen:
            raise PreflightConfigError(f"{flag} declares role {role!r} twice")
        seen.add(role)
        passes.append(AcquisitionPass(role=role, path=Path(path_value).expanduser()))
    return tuple(passes)


RETIREMENT_COLUMNS = ["analysis_id", "reason"]


def read_retirements(path: Path) -> dict[str, str]:
    """``analysis_id -> reason`` from a reviewed retirement table (#491).

    Exact headers, a non-empty id and reason on every row, no id twice.
    """
    retired: dict[str, str] = {}
    with Path(path).open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        if reader.fieldnames != RETIREMENT_COLUMNS:
            raise InventoryError(f"{path}: expected exact TSV headers {RETIREMENT_COLUMNS}")
        for number, row in enumerate(reader, 2):
            analysis_id = (row["analysis_id"] or "").strip()
            reason = (row["reason"] or "").strip()
            if not analysis_id or not reason:
                raise InventoryError(f"{path}:{number}: analysis_id and reason must be non-empty")
            if analysis_id in retired:
                raise InventoryError(f"{path}:{number}: {analysis_id} is retired twice")
            retired[analysis_id] = reason
    return retired


def retire_analyses(
    merged: Sequence[Mapping[str, str]],
    pass_rows: Sequence[tuple[str, Sequence[Mapping[str, str]]]],
    retired: Mapping[str, str],
) -> tuple[list[dict[str, str]], dict[str, dict[str, str]]]:
    """Remove the retired Analyses from ``merged``; return what is kept and what was retired.

    ``pass_rows`` is each pass's ``(role, rows)``, earliest first, as read.
    """
    last_pass = {row["analysis_id"]: role for role, rows in pass_rows for row in rows}
    unknown = sorted(set(retired) - set(last_pass))
    if unknown:
        raise InventoryError(
            f"the retirement table names {len(unknown)} Analysis(es) no acquisition pass "
            f"covers: {', '.join(unknown[:10])}"
        )
    kept: list[dict[str, str]] = []
    record: dict[str, dict[str, str]] = {}
    for row in merged:
        analysis_id = row["analysis_id"]
        if analysis_id in retired:
            record[analysis_id] = {
                "reason": retired[analysis_id],
                "status": row["status"],
                "last_pass": last_pass[analysis_id],
            }
        else:
            kept.append(dict(row))
    return kept, record


def read_repair_records(path: Path, only: set[str] | None = None) -> dict[str, tuple[Path, dict[str, Any]]]:
    """Read repair-source records, refusing an incomplete identity before writing a manifest.

    ``only`` reads just those Analyses' records (``<id>.repair.json``), from a directory that
    may hold other collections' records too.
    """
    records: dict[str, tuple[Path, dict[str, Any]]] = {}
    digest = re.compile(r"\A[0-9a-f]{64}\Z")
    found = (sorted(path.glob("*.repair.json")) if only is None
             else [p for p in (path / f"{a}.repair.json" for a in sorted(only)) if p.is_file()])
    for record_path in found:
        record = json.loads(record_path.read_text(encoding="utf-8"))
        analysis_id = str(record.get("analysis_id") or "")
        if not analysis_id or analysis_id in records:
            raise InventoryError(f"{record_path}: missing or repeated repair analysis_id {analysis_id!r}")
        for column in ("fault", "repair", "source_file", "output_file", "repair_tool", "repair_tool_version"):
            if not str(record.get(column) or ""):
                raise InventoryError(f"{record_path}: repair record needs {column}")
        for column in ("source_sha256", "output_sha256"):
            if not digest.fullmatch(str(record.get(column) or "")):
                raise InventoryError(f"{record_path}: repair record needs a lower-case {column}")
        if type(record.get("output_bytes")) is not int or record["output_bytes"] < 0:
            raise InventoryError(f"{record_path}: repair record needs a non-negative integer output_bytes")
        records[analysis_id] = (record_path, record)
    if not records and only is None:
        raise InventoryError(f"{path}: no *.repair.json records")
    return records


def read_decided_repairs(path: Path) -> dict[str, str]:
    """``analysis_id -> repair`` from ``release_policy.effect_scale_decisions``'s table; blank for none."""
    with Path(path).open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        if not {"analysis_id", "repair"} <= set(reader.fieldnames or ()):
            raise InventoryError(f"{path}: an effect-scale decisions table needs analysis_id and repair")
        return {row["analysis_id"]: (row["repair"] or "").strip() for row in reader}


def read_replaced(path: Path) -> set[str]:
    """The Analyses an Increment's replacements table names."""
    with Path(path).open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        if "analysis_id" not in (reader.fieldnames or ()):
            raise InventoryError(f"{path}: a replacements table needs analysis_id")
        return {row["analysis_id"] for row in reader if row["analysis_id"]}


def _decided_repairs(
    records: Mapping[str, tuple[Path, dict[str, Any]]], listed: Mapping[str, list[dict[str, Any]]],
    decided: Mapping[str, str], replaced: set[str],
) -> tuple[dict[str, tuple[Path, dict[str, Any]]], dict[str, str]]:
    """The repair records to use, by the current decision, and those left unused, with why."""
    used: dict[str, tuple[Path, dict[str, Any]]] = {}
    unused: dict[str, str] = {}
    problems: list[str] = []
    for analysis_id, steps in sorted(listed.items()):
        wanted = decided.get(analysis_id, "")
        if steps and steps[-1]["step"] == "repair":
            made = str(read_record_repair(steps[-1]))
            if made != wanted:
                problems.append(f"{analysis_id}: the splice list names a copy repaired by {made}, and the "
                                f"decisions now give {wanted or 'no repair'}")
        elif wanted:
            problems.append(f"{analysis_id}: the decisions give the repair {wanted}, and the splice list names "
                            "no copy repaired by it")
    for analysis_id, (path, record) in sorted(records.items()):
        wanted = decided.get(analysis_id, "")
        if replaced and analysis_id not in replaced | set(listed):
            unused[analysis_id] = f"{path}: the Increment neither replaces nor lists it"
        elif record["repair"] == wanted:
            used[analysis_id] = (path, record)
        elif not wanted:
            unused[analysis_id] = (f"{path} repairs it by {record['repair']}, which the decisions no longer give: "
                                   "it reads its original download")
        else:
            problems.append(f"{analysis_id}: {path} repairs it by {record['repair']}, and the decisions give {wanted}")
    for analysis_id in sorted(replaced - set(listed)):
        wanted = decided.get(analysis_id, "")
        if wanted and analysis_id not in used:
            problems.append(f"{analysis_id}: the decisions give the repair {wanted}, and no repair record of it "
                            "is given (--repairs)")
    if problems:
        raise InventoryError(f"{len(problems)} repaired cop(ies) disagree with the current effect-scale decisions: "
                             + "; ".join(problems[:10]))
    return used, unused


def _follow_decided_repairs(
    files: Mapping[str, Path], decided: Mapping[str, str], repairs: Path,
) -> tuple[dict[str, Path], dict[str, str]]:
    """Each listed study the decisions now repair, read from the decided repair of the file the list names.

    The list may predate a decision (an owner's reversal after it was drawn). A study whose
    listed file carries no record of its decided repair is read from ``<repairs>/<id>.repair.json``'s
    copy when that record makes exactly the decided repair of exactly the listed file; its chain
    is then followed, and every file in it hashed and checked, as any listed file's. Anything
    else is left for `_decided_repairs` to refuse.
    """
    chosen = dict(files)
    followed: dict[str, str] = {}
    for analysis_id, path in sorted(files.items()):
        wanted = decided.get(analysis_id, "")
        beside = path.parent / f"{file_lineage.stem(path)}.repair.json"
        if not wanted or (beside.is_file() and file_lineage.read_record(beside).get("repair") == wanted):
            continue
        record_path = repairs / f"{analysis_id}.repair.json"
        if not record_path.is_file():
            continue
        record = file_lineage.read_record(record_path)
        if record.get("repair") == wanted and Path(str(record.get("source_file", ""))).resolve() == path.resolve():
            chosen[analysis_id] = Path(str(record["output_file"]))
            followed[analysis_id] = f"{path} -> {record['output_file']} ({wanted}, {record_path})"
    return chosen, followed


def read_record_repair(step: Mapping[str, Any]) -> str:
    return str(file_lineage.read_record(Path(step["record"])).get("repair") or "")


def _repair_parameters(record: Mapping[str, Any]) -> str:
    """The record's ``repair_parameters`` cell: its case fraction and expected effective N, or blank."""
    parameters = {name: record[name] for name in REPAIR_PARAMETERS if record.get(name) is not None}
    return repair_parameters_text(parameters) if parameters else ""


def _from_download(row: Mapping[str, str]) -> file_lineage.Earlier:
    """The GWAS Catalog's origin for ``file_lineage.derivation``: the download this manifest keeps.

    A file with no record beside it must be those bytes; where it is, the chain is complete.
    """
    def earlier(path: Path, sha256: str) -> list[dict[str, Any]]:
        if sha256 == row["sha256"]:
            return []
        raise file_lineage.ChainError(
            "error",
            f"{path} (sha256 {sha256}) has no record beside it saying how it was made, and it is not the "
            f"download this manifest keeps (sha256 {row['sha256']}, {row['data_file']})",
        )
    return earlier


def _require_repair_of(row: dict[str, str], repair: dict[str, Any]) -> None:
    """Refuse a repair that was not made from the download this manifest keeps.

    A later pass can bring new bytes for an Analysis; a repair of the earlier bytes
    would put them back. A repair counts only when its source is the winning
    download, or the panel-frequency fill of it (``panel_frequency`` writes a
    ``<id>.frequency.json`` beside the filled copy, naming both checksums), followed
    by ``file_lineage``.
    """
    try:
        file_lineage.derivation(Path(repair["source_file"]), repair["source_sha256"], earlier=_from_download(row))
    except file_lineage.ChainError as exc:
        raise InventoryError(
            f"{row['analysis_id']}: the repair was made from sha256 {repair['source_sha256']}, but the "
            f"download this manifest keeps is sha256 {row['sha256']}, and no panel-frequency record "
            f"links them ({exc}); repair the kept download again"
        ) from exc


#: The splice list's set for this collection's studies, and the status of a study in the splice.
SPLICE_SET, SPLICE_IN = "ebi", "in"
SPLICE_LIST_COLUMNS = ("analysis_id", "set", "status", "source_file")


def read_splice_list(path: Path) -> dict[str, Path]:
    """``analysis_id -> source_file`` of each GWAS Catalog study in the splice (#647).

    The list must have its four columns; a study listed twice, or one with no file, is refused.
    """
    with Path(path).open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        missing = [c for c in SPLICE_LIST_COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            raise InventoryError(f"{path}: the splice list has no {', '.join(missing)} column")
        files: dict[str, Path] = {}
        for number, row in enumerate(reader, 2):
            if row["set"] != SPLICE_SET or row["status"] != SPLICE_IN:
                continue
            analysis_id, source = (row["analysis_id"] or "").strip(), (row["source_file"] or "").strip()
            if not analysis_id or not source:
                raise InventoryError(f"{path}:{number}: a study in the splice needs analysis_id and source_file")
            if analysis_id in files:
                raise InventoryError(f"{path}:{number}: {analysis_id} is listed twice")
            files[analysis_id] = Path(source)
    return files


def splice_derivations(
    merged: Mapping[str, Mapping[str, str]], files: Mapping[str, Path], *, workers: int,
    cache: file_lineage.HashCache | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Each listed study's steps from the download this manifest keeps to the file the list names.

    The records beside each listed file are followed to the download (``file_lineage``). Every
    distinct file the chains name, the listed ones and every file before them, is hashed once,
    in parallel, through ``cache`` (a file unchanged since a run that hashed it is not read
    again), and must be the bytes its records claim (``check_claims``), as the legacy writer
    holds its chains. ``[]`` where the list names the download itself. Every problem is
    refused at once, by study.
    """
    cache = cache if cache is not None else file_lineage.HashCache(None)
    hashes = cache.hash_all([str(path) for path in files.values()], workers)
    walked: dict[str, tuple[list[dict[str, Any]], dict[str, str]]] = {}
    problems: list[str] = []
    for analysis_id, path in sorted(files.items()):
        row = merged.get(analysis_id)
        if row is None or row["status"] not in READY_STATUSES:
            problems.append(f"{analysis_id}: no acquisition pass holds a ready download of it")
            continue
        sha256 = hashes.get(str(path))
        if sha256 is None:
            problems.append(f"{analysis_id}: {path} is not a file")
            continue
        try:
            steps = file_lineage.derivation(path, sha256, earlier=_from_download(row))
            walked[analysis_id] = (steps, file_lineage.claims(steps))
        except file_lineage.ChainError as exc:
            problems.append(f"{analysis_id}: {exc}")
    hashes.update(cache.hash_all([location for _, claimed in walked.values() for location in claimed], workers))
    derivations: dict[str, list[dict[str, Any]]] = {}
    for analysis_id, (steps, claimed) in walked.items():
        try:
            file_lineage.check_claims(claimed, hashes)
        except file_lineage.ChainError as exc:
            problems.append(f"{analysis_id}: {exc}")
            continue
        derivations[analysis_id] = steps
    if problems:
        raise InventoryError(
            f"{len(problems)} splice-list file(s) cannot be followed to the download this manifest keeps: "
            + "; ".join(sorted(problems)[:10])
        )
    return derivations


def write_from_passes(
    passes: Sequence[AcquisitionPass], out: Path, *, retire: Path | None = None,
    repairs: Path | None = None, splice_list: Path | None = None, workers: int | None = None,
    hash_cache: Path | None = None, replacements: Path | None = None, effect_scale_decisions: Path | None = None,
) -> Path:
    """Overlay ``passes`` (earliest first) into one Acquisition Manifest; return its sidecar path.

    ``retire`` is a reviewed table of Analyses to leave out, with a reason each:
    the candidates ``ebi-studies.r``'s refreshed candidate table no longer lists
    (#491). Every retired Analysis is recorded in the sidecar. ``splice_list`` points each
    GWAS Catalog study in the splice at the file the list names (see the module docstring);
    a study ``repairs`` also names must be listed at its repaired copy.

    ``effect_scale_decisions`` (the release config's table) chooses each repair, not the
    records on disk (#647 review): a listed file ending in a repair, and a ``repairs`` record
    used, must be the repair the table now decides; a ``replacements`` study the table decides
    no repair for reads its original download, any record left for it unused and recorded;
    and one it decides a repair for must have that repaired copy. With ``replacements``, a
    record of a study the Increment neither replaces nor lists is left unused, so ``repairs``
    may be the shared directory of repaired copies.
    """
    if not passes:
        raise InventoryError("an Acquisition Manifest needs at least one download pass")
    read = [(entry.role, read_acquisition_pass(entry.path)) for entry in passes]
    merged, overrides = merge_acquisition_manifests(read)
    reject_ready_regressions(read, {row["analysis_id"]: row for row in merged})
    retired: dict[str, dict[str, str]] = {}
    if retire is not None:
        merged, retired = retire_analyses(merged, read, read_retirements(retire))
    replaced = read_replaced(replacements) if replacements is not None else set()
    repair_records = read_repair_records(repairs, replaced or None) if repairs is not None else {}
    unknown = sorted(set(repair_records) - {row["analysis_id"] for row in merged})
    if unknown:
        raise InventoryError(f"repair records for Analyses not acquired: {', '.join(unknown[:5])}")
    listed: dict[str, list[dict[str, Any]]] = {}
    decided = read_decided_repairs(effect_scale_decisions) if effect_scale_decisions is not None else None
    followed: dict[str, str] = {}
    if splice_list is not None:
        cache = file_lineage.HashCache(hash_cache)
        files = read_splice_list(splice_list)
        if decided is not None and repairs is not None:
            files, followed = _follow_decided_repairs(files, decided, Path(repairs))
        listed = splice_derivations(
            {row["analysis_id"]: row for row in merged}, files,
            workers=workers or file_lineage.default_workers(), cache=cache)
        cache.save()
        disagree = sorted(
            a for a in set(listed) & set(repair_records)
            if Path(listed[a][-1]["output"]["location"] if listed[a] else "").resolve()
            != Path(repair_records[a][1]["output_file"]).resolve()
        )
        if disagree:
            raise InventoryError(
                f"the splice list and --repairs name different files for {', '.join(disagree[:10])}")
    unused: dict[str, str] = {}
    if decided is not None:
        repair_records, unused = _decided_repairs(repair_records, listed, decided, replaced)
    columns = [canonical for _, canonical in COLUMN_MAP]
    if repair_records or any(listed.values()):
        columns += ["original_location", "original_sha256", "reformat_tool", "fault", "repair", "repair_parameters"]
    rows = []
    for row in merged:
        canonical = {name: row[column] for column, name in COLUMN_MAP}
        if row["analysis_id"] in repair_records and row["analysis_id"] not in listed:
            if row["status"] not in READY_STATUSES:
                raise InventoryError(f"{row['analysis_id']}: a repair needs a ready source row")
            _, repair = repair_records[row["analysis_id"]]
            _require_repair_of(row, repair)
            canonical.update({
                "location": repair["output_file"], "bytes": str(repair["output_bytes"]),
                "sha256": repair["output_sha256"], "original_location": repair["source_file"],
                "original_sha256": repair["source_sha256"],
                "reformat_tool": f"{repair['repair_tool']} {repair['repair_tool_version']}",
                "fault": repair["fault"], "repair": repair["repair"],
                # What the copy was made with, bound to it by its sha256 (#643): generation compares it
                # with the reviewed counts, so a copy made with other counts is never built under them.
                "repair_parameters": _repair_parameters(repair),
            })
        steps = listed.get(row["analysis_id"])
        if steps:
            last = steps[-1]["output"]
            canonical.update({
                "location": last["location"], "bytes": str(Path(last["location"]).stat().st_size),
                "sha256": last["sha256"], "fault": "", "repair": "", "repair_parameters": "",
                **(file_lineage.changed_file_cells(steps) or {}),
            })
        rows.append(canonical)
    out = Path(out)
    write_connector(out, ACQUISITION_MANIFEST, columns, rows)
    try:
        manifest = load_acquisition_manifest(out)
    except InventoryError:
        record_files.stored(out).unlink()
        raise
    sidecar = pass_lineage_path(out)
    document: dict[str, Any] = {
        "acquisition_manifest": str(out),
        "sha256": manifest.sha256,
        "rows": len(manifest.entries),
        "readiness_counts": manifest.readiness_counts,
        "written_by": "manifest_generation.providers.gwas_catalog.write_acquisition_manifest",
        "overlay_rule": "passes earliest first; a later pass wins for every analysis_id it covers "
        "and may not regress a ready Analysis",
        "passes": [
            {
                "role": entry.role,
                "path": str(entry.path),
                "sha256": sha256_file(entry.path),
                "bytes": entry.path.stat().st_size,
                "rows": len(rows),
                "readiness_counts": counts(row["status"] for row in rows),
                "overrides": overrides[entry.role],
            }
            for entry, (_, rows) in zip(passes, read)
        ],
    }
    if repair_records:
        document["repairs"] = {
            "path": str(repairs),
            "analyses": {
                analysis_id: {
                    "path": str(record_path), "sha256": sha256_file(record_path),
                    "fault": record["fault"], "repair": record["repair"],
                    "source_sha256": record["source_sha256"], "output_sha256": record["output_sha256"],
                }
                for analysis_id, (record_path, record) in repair_records.items()
            },
        }
    if effect_scale_decisions is not None:
        document["effect_scale_decisions"] = {"path": str(effect_scale_decisions),
                                              "sha256": sha256_file(Path(effect_scale_decisions))}
        document["unused_repairs"] = unused
        document["decided_repairs_followed"] = followed
    if splice_list is not None:
        document["splice_list"] = {
            "path": str(splice_list),
            "sha256": sha256_file(Path(splice_list)),
            "studies": len(listed),
            "rule": "each listed file hashed and followed, record by record, to the download this manifest keeps",
            "derivations": listed,
        }
    if retire is not None:
        document["retired"] = {
            "path": str(retire),
            "sha256": sha256_file(Path(retire)),
            "analyses": retired,
        }
    atomic_write(sidecar, yaml.safe_dump(document, sort_keys=False, default_flow_style=False, width=100))
    return sidecar


def passes_from_config(path: Path) -> tuple[AcquisitionPass, ...]:
    """The ordered passes a candidate-workflow config declares in ``source.inventory.freeze_inputs``."""
    document: Mapping[str, Any] = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    try:
        raw = document["source"]["inventory"]["freeze_inputs"]
    except (KeyError, TypeError):
        raise InventoryError(f"{path} declares no source.inventory.freeze_inputs") from None
    return parse_freeze_inputs(raw, Path(path))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--config", type=Path, help="a config whose source.inventory.freeze_inputs lists the passes")
    source.add_argument("--pass", dest="passes", action="append", metavar="ROLE=PATH",
                        help="one download pass; repeatable, earliest first")
    parser.add_argument("--retire", type=Path,
                        help="a reviewed TSV (analysis_id, reason) of Analyses to leave out (#491)")
    parser.add_argument("--repairs", type=Path, help="directory of repair-source *.repair.json records")
    parser.add_argument("--splice-list", type=Path,
                         help="the splice list (#647): each GWAS Catalog study in the splice is read from its source_file")
    parser.add_argument("--workers", type=int, default=file_lineage.default_workers(),
                        help="files hashed at once for --splice-list")
    parser.add_argument("--effect-scale-decisions", type=Path,
                        help="release_policy.effect_scale_decisions' table: it, not the records on disk, chooses "
                             "each repair")
    parser.add_argument("--replacements", type=Path,
                        help="the Increment's replacements table, each held to its decided repair")
    parser.add_argument("--hash-cache", type=Path,
                        help="sha256 by path, size and mtime, kept between runs, for --splice-list's chains")
    parser.add_argument("--out", required=True, type=Path, help="the Acquisition Manifest to write")
    args = parser.parse_args(argv)
    try:
        passes = passes_from_config(args.config) if args.config else parse_pass_arguments(args.passes, flag="--pass")
        sidecar = write_from_passes(passes, args.out, retire=args.retire, repairs=args.repairs,
                                    splice_list=args.splice_list, workers=args.workers,
                                    hash_cache=args.hash_cache, replacements=args.replacements,
                                    effect_scale_decisions=args.effect_scale_decisions)
    except InventoryError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Acquisition Manifest {args.out} written from {len(passes)} pass(es); provenance {sidecar}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
