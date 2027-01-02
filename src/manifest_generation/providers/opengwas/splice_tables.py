"""The splice's declaration tables, derived from the list, the decisions and the published bundle (#647).

    pixi run opengwas-legacy splice-tables --out <dir> --config <the bundle's release config> \\
        --acquisition-manifest <the Catalog manifest step 2 wrote> [--resolved <rendered analyses.tsv>] \
        [--only <a narrowed run's roster>]

writes the three tables ``generate-candidate --increment`` takes:

- ``roster.tsv``: every study the splice list takes (``status`` ``in``) and every replacement.
- ``readmissions.tsv``: each listed study the bundle holds as an excluded audit row (ADR 0046
  §8). ``changed`` and ``evidence`` are read from its records: the frequency record beside the
  file it is read from (or beside the file its repair record names), the reviewed decision of
  its repair, and the owner's ruling ADR 0046 records. ``never_admitted`` is written where
  ``release.yaml`` names the study: the sentences that name it, quoted, and that every
  committed revision of the bundle's ``analyses.tsv`` excludes it.
- ``replacements.tsv``: each Analysis the Store admits whose reviewed effect-scale decision
  says ``rebuild`` (ADR 0046 §11). ``fault`` is the decision's reason, ``issue`` the first issue
  its source cites, and a reviewed MAF floor above the published one moves with its reason.

Run first without ``--acquisition-manifest``: every study is placed and checked, and only
``replaced-ids.tsv`` is written, the ids step 2's ``--replacements`` takes so that the manifest
holds each replacement's decided copy. Then run again naming that manifest.

``repaired`` names the build inputs the rebuilt row changes, and the contract refuses any other
set. The file's checksum, the decided case counts and the decided stored scale are known from
the records; ``original_sd`` and the other scale columns are the resolver's, known only once the
Analysis is resolved. So a table derived before resolution is provisional: resolve and render
with ``generate-candidate --increment --stage resolve``, then ``--stage render``, and derive again
with ``--resolved`` naming ``<work root>/<store>/increment/bundle/analyses.tsv``, which reads
``repaired`` off the rows.

A run narrowed to a few studies takes these tables filtered to its studies (``--only``): every
study is placed from the full inputs, because a replacement's checksum change is read from a
manifest that names every replacement's decided copy, and only the run's replacements need
resolved rows.

Nothing is written unless every study is placed. A study none of these rules places, or one
whose reason no record gives, is refused, every one in one message; no reason is ever composed
without its record.
"""

from __future__ import annotations

import csv
import io
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Collection, Mapping, Sequence

from ogstores import increment as increment_module
from ogstores import record_files

#: A decision whose reason starts so rebuilds a published Analysis (`effect-scale-decisions.tsv`).
REBUILD = "rebuild"
#: The bundle's reason for the audit rows #640's frequencies answer.
NO_ELIGIBLE_ROWS = "excluded: no_build_eligible_rows"
ISSUES = "https://github.com/opengwas/opengwasdb-stores/issues/"
#: The owner's ruling a panel-filled re-admission rests on, as ADR 0046 records it.
PANEL_RULING = ("ADR 0046 §8: the owner's ruling of 26 December 2026 that a study with no allele frequency "
                "takes the EUR LD panel's (#640)")
ROSTER_COLUMNS = ("analysis_id",)
#: The first pass's output: the replacements' ids, which the Acquisition Manifest's writer takes.
REPLACED_IDS = "replaced-ids.tsv"
READMISSION_COLUMNS = ("analysis_id", "changed", "evidence", "never_admitted")
REPLACEMENT_COLUMNS = ("analysis_id", "fault", "issue", "repaired", "filter_evidence", "maf_threshold")
#: The build inputs a replacement names in `repaired`, in the bundle's column order.
BUILD_INPUTS = tuple(c for columns in increment_module.REPLACEMENT_BUILD_INPUTS.values() for c in columns)


class SpliceTablesError(ValueError):
    """A study the rules cannot place: nothing is written."""


@dataclass
class Tables:
    roster: list[str] = field(default_factory=list)
    readmissions: list[dict[str, str]] = field(default_factory=list)
    replacements: list[dict[str, str]] = field(default_factory=list)
    additions: int = 0
    #: Replacements whose `repaired` was read off resolved rows (all of them, or none).
    resolved: bool = False


def derive(
    splice: Sequence[Mapping[str, str]], bundle_rows: Mapping[str, Mapping[str, str]], release_text: str,
    decisions: Mapping[str, Any], floors: Mapping[str, Any], exclusions: Mapping[str, Any], *,
    history: Sequence[Mapping[str, Mapping[str, str]]] | None, manifest_sha256: Mapping[str, str] | None,
    resolved: Mapping[str, Mapping[str, str]] | None = None, store_id: str = "OGS-00011",
    only: Collection[str] | None = None,
) -> Tables:
    """The three tables, or SpliceTablesError naming every study that cannot be placed.

    ``only`` is a narrowed run's roster. Every study is still placed from the full inputs, so a
    replacement's checksum change is read from the manifest that names every decided copy; the
    tables then keep only those studies, and only their replacements need resolved rows (#647)."""
    problems: list[str] = []
    tables = Tables(resolved=resolved is not None)
    readmitted: list[str] = []
    for row in splice:
        if row.get("status") != "in":
            continue
        analysis_id = row["analysis_id"]
        held = bundle_rows.get(analysis_id)
        if held is None:
            tables.roster.append(analysis_id)
            tables.additions += 1
        elif not _excluded(held):
            problems.append(f"{analysis_id}: listed, but {store_id} admits it; a rebuild is decided, not listed")
        elif not (held.get("inclusion_reason") or "").startswith(NO_ELIGIBLE_ROWS):
            problems.append(f"{analysis_id}: excluded as {held.get('inclusion_reason')!r}, which no frequency record "
                            "answers")
        else:
            entry = _readmission(analysis_id, row, decisions, problems)
            if entry is not None:
                tables.roster.append(analysis_id)
                tables.readmissions.append(entry)
                readmitted.append(analysis_id)
    named = increment_module.named_in_text(release_text, readmitted)
    for entry in tables.readmissions:
        if entry["analysis_id"] in named:
            entry["never_admitted"] = _never_admitted(entry["analysis_id"], release_text, history, store_id, problems)
    undecidable: list[str] = []
    for analysis_id in sorted(decisions):
        decision = decisions[analysis_id]
        if not str(decision.reason).startswith(REBUILD):
            continue
        entry = _replacement(analysis_id, decision, bundle_rows.get(analysis_id), floors.get(analysis_id),
                             exclusions, manifest_sha256,
                             resolved if only is None or analysis_id in only else None,
                             problems, undecidable, store_id)
        if entry is not None:
            tables.roster.append(analysis_id)
            tables.replacements.append(entry)
    if undecidable:
        problems.append(
            f"{len(undecidable)} replacement(s) whose records show no changed build input, so their `repaired` is "
            f"known only once resolved: {', '.join(undecidable)}. Resolve and render with `generate-candidate "
            "--increment --stage resolve`, then `--stage render`, and derive again with --resolved <work root>/<store>/increment/bundle/analyses.tsv. "
            "A narrowed run's manifest, written for its studies alone, shows no replacement's checksum change: "
            "derive from the full Acquisition Manifest, which names every replacement's decided copy, with --only "
            "the run's roster")
    if only is not None:
        taken = set(tables.roster)
        problems += [f"{a}: named in --only, but the splice does not take it" for a in sorted(set(only) - taken)]
        keep = set(only)
        tables.roster = [a for a in tables.roster if a in keep]
        tables.readmissions = [r for r in tables.readmissions if r["analysis_id"] in keep]
        tables.replacements = [r for r in tables.replacements if r["analysis_id"] in keep]
        held = {r["analysis_id"] for r in (*tables.readmissions, *tables.replacements)}
        tables.additions = sum(1 for a in tables.roster if a not in held)
    if problems:
        raise SpliceTablesError(f"{len(problems)} stud{'y' if len(problems) == 1 else 'ies'} the splice tables cannot "
                                "place; nothing was written:\n  - " + "\n  - ".join(problems))
    return tables


def _excluded(row: Mapping[str, str]) -> bool:
    return (row.get("exclude_from_build") or "").strip().lower() == "true"


def _record(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def _beside(source_file: str, suffix: str) -> Path:
    path = Path(source_file)
    return path.with_name(path.name.split(".", 1)[0] + suffix)


def _readmission(analysis_id: str, row: Mapping[str, str], decisions: Mapping[str, Any],
                 problems: list[str]) -> dict[str, str] | None:
    """What changed for an excluded audit row, read from its records; None (and a problem) without them."""
    listed = row.get("source_file") or ""
    frequency_path = _beside(listed, ".frequency.json")
    frequency = _record(frequency_path)
    repair_path = _beside(listed, ".repair.json")
    repair = _record(repair_path) if frequency is None else None
    if frequency is None and repair is not None and repair.get("source_file"):
        frequency_path = _beside(str(repair["source_file"]), ".frequency.json")
        frequency = _record(frequency_path)
    if frequency is None:
        problems.append(f"{analysis_id}: no frequency record beside {listed} or the file its repair names, so "
                        "nothing says what changed")
        return None
    source = str(frequency.get("frequency_source") or "")
    if source.startswith("source:"):
        changed = [f"its allele frequencies are read from its own `{source.removeprefix('source:')}` column"]
        evidence = [f"frequency record {frequency_path} (output sha256 {frequency.get('output_sha256')})"]
    elif source and source == frequency.get("panel_id"):
        gaps = " for the variants its own frequencies leave blank" if frequency.get("fill_gaps") else ""
        changed = [f"its missing allele frequencies are the EUR LD panel {source}'s{gaps}"]
        evidence = [f"frequency record {frequency_path} (output sha256 {frequency.get('output_sha256')})", PANEL_RULING]
    else:
        problems.append(f"{analysis_id}: its frequency record {frequency_path} names frequency_source {source!r}, "
                        "neither its LD panel nor a column of its own")
        return None
    decision = decisions.get(analysis_id)
    if decision is not None and decision.repair:
        changed.append(f"its source repaired by {decision.repair}")
        evidence.insert(1, f"effect-scale decision: {decision.repair} ({decision.source})")
    return {"analysis_id": analysis_id, "changed": "; ".join(changed), "evidence": "; ".join(evidence),
            "never_admitted": ""}


def _sentences(text: str, analysis_id: str) -> list[str]:
    """The sentences of release.yaml's prose that name `analysis_id`, whitespace folded."""
    flat = re.sub(r"\s+", " ", text.replace("''", "'"))
    found = []
    for sentence in re.split(r"(?<=\.)\s+(?=[A-Z])", flat):
        if analysis_id in increment_module.named_in_text(sentence, [analysis_id]):
            found.append(sentence.strip())
    return found


def _never_admitted(analysis_id: str, text: str, history: Sequence[Mapping[str, Mapping[str, str]]] | None,
                    store_id: str, problems: list[str]) -> str:
    if not history:
        problems.append(f"{analysis_id}: release.yaml names it, and with no committed history of {store_id}'s "
                        "analyses.tsv nothing shows it was never admitted")
        return ""
    admitted = [i for i, rows in enumerate(history) if analysis_id in rows and not _excluded(rows[analysis_id])]
    if admitted:
        problems.append(f"{analysis_id}: release.yaml names it, and {len(admitted)} committed revision(s) of "
                        f"{store_id}'s analyses.tsv admit it: a removal, which never comes back by re-admission")
        return ""
    quoted = " … ".join(f"“{s}”" for s in _sentences(text, analysis_id))
    return (f"release.yaml names it in {quoted}; each of the {len(history)} committed revisions of {store_id}'s "
            "analyses.tsv holds it excluded or not at all, so it was never admitted")


def _replacement(analysis_id: str, decision: Any, held: Mapping[str, str] | None, floor: Any,
                 exclusions: Mapping[str, Any], manifest_sha256: Mapping[str, str] | None,
                 resolved: Mapping[str, Mapping[str, str]] | None, problems: list[str], undecidable: list[str],
                 store_id: str) -> dict[str, str] | None:
    if held is None or _excluded(held):
        problems.append(f"{analysis_id}: its decision rebuilds it, but {store_id} does not admit it")
        return None
    if analysis_id in exclusions:
        problems.append(f"{analysis_id}: its decision rebuilds it, and a reviewed exclusion removes it")
        return None
    issue = re.search(r"#(\d+)", str(decision.source))
    if issue is None:
        problems.append(f"{analysis_id}: its decision's source {decision.source!r} cites no issue")
        return None
    entry = {"analysis_id": analysis_id, "fault": str(decision.reason), "issue": ISSUES + issue.group(1),
             "repaired": "", "filter_evidence": "", "maf_threshold": ""}
    if floor is not None and _number(floor.value) > _number(held.get("maf_threshold")):
        entry["maf_threshold"], entry["filter_evidence"] = str(floor.value), str(floor.reason)
    if resolved is not None:
        after = resolved.get(analysis_id)
        if after is None or _excluded(after):
            problems.append(f"{analysis_id}: the resolved rows hold no admitted row for it"
                            + (f" ({after.get('inclusion_reason')})" if after else "")
                            + ("; a narrowed run resolves only its own studies: give --only its roster"
                               if after is None else ""))
            return None
        entry["repaired"] = ",".join(c for c in BUILD_INPUTS if (held.get(c) or "") != (after.get(c) or ""))
    elif manifest_sha256 is None:
        return entry  # the first pass: only the ids, for the Acquisition Manifest's --replacements
    else:
        if analysis_id not in manifest_sha256:
            problems.append(f"{analysis_id}: the Acquisition Manifest names no file for it, so its checksum is unknown")
            return None
        shown = []
        if manifest_sha256[analysis_id] != held.get("checksum"):
            shown.append("checksum")
        if decision.scale and decision.scale != held.get("stored_effect_scale"):
            shown.append("stored_effect_scale")
        if decision.n_cases:
            shown += [c for c, v in (("n_cases", decision.n_cases), ("n_controls", decision.n_controls))
                      if v != (held.get(c) or "")]
        entry["repaired"] = ",".join(c for c in BUILD_INPUTS if c in shown)
    if not entry["repaired"] and not entry["maf_threshold"]:
        undecidable.append(analysis_id)
        return None
    return entry


def _number(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _tsv(columns: Sequence[str], rows: Sequence[Mapping[str, str]]) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=list(columns), delimiter="\t", lineterminator="\n", extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue()


def write(tables: Tables, out_dir: Path) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    texts = {
        "roster.tsv": _tsv(ROSTER_COLUMNS, [{"analysis_id": a} for a in tables.roster]),
        "readmissions.tsv": _tsv(READMISSION_COLUMNS, tables.readmissions),
        "replacements.tsv": _tsv(REPLACEMENT_COLUMNS, tables.replacements),
    }
    written = {}
    for name, text in texts.items():
        path = out_dir / name
        staged = path.with_name(f".{name}.partial")
        staged.write_text(text, encoding="utf-8")
        staged.replace(path)
        written[name] = path
    return written


def read_rows(path: Path, key: str = "analysis_id") -> dict[str, dict[str, str]]:
    with record_files.open_text(path) as handle:
        return {row[key]: row for row in csv.DictReader(handle, delimiter="\t")}


def analyses_history(analyses: Path) -> list[dict[str, dict[str, str]]]:
    """Every committed revision of `analyses` in its git checkout, oldest first; empty outside one."""
    analyses = Path(analyses).resolve()
    try:
        top = subprocess.run(["git", "-C", str(analyses.parent), "rev-parse", "--show-toplevel"],
                             check=True, capture_output=True, text=True).stdout.strip()
        relative = analyses.relative_to(Path(top).resolve()).as_posix()
        revisions = subprocess.run(["git", "-C", top, "log", "--format=%H", "--reverse", "--", relative],
                                   check=True, capture_output=True, text=True).stdout.split()
    except (subprocess.CalledProcessError, OSError, ValueError):
        return []
    history = []
    for revision in revisions:
        text = subprocess.run(["git", "-C", top, "show", f"{revision}:{relative}"],
                              check=True, capture_output=True, text=True).stdout
        history.append({row["analysis_id"]: row for row in csv.DictReader(io.StringIO(text), delimiter="\t")})
    return history


def main(args: Any) -> int:
    """`opengwas-legacy splice-tables`: read the inputs, derive, write; print what was written."""
    from manifest_generation import REPO_ROOT
    from manifest_generation.candidate_workflow import load_candidate_configuration
    from manifest_generation.providers.opengwas.legacy import CONFIG, current_inputs
    from manifest_generation.providers.opengwas.legacy_inputs import load_snapshot
    from ogstores import bundle as bundle_module

    if args.splice_list:
        splice = list(read_rows(args.splice_list).values())
    else:
        splice = load_snapshot(current_inputs(CONFIG)).tables["splice-list.tsv"]
    config = load_candidate_configuration(args.config, args.repo_root or REPO_ROOT)
    b = bundle_module.load(args.store_id, registry_root=args.registry_root)
    manifest = ({a: r["sha256"] for a, r in read_rows(args.acquisition_manifest, "source_analysis_id").items()}
                if args.acquisition_manifest else None)
    first = args.acquisition_manifest is None and args.resolved is None
    tables = derive(
        splice, read_rows(b.analyses_path), (b.root / "release.yaml").read_text(encoding="utf-8"),
        config.effect_scale_decisions, config.maf_threshold_overrides, config.reviewed_exclusions,
        history=analyses_history(b.analyses_path), manifest_sha256=manifest,
        resolved=read_rows(args.resolved) if args.resolved else None, store_id=args.store_id,
        only=set(read_rows(args.only)) if args.only else None)
    if first:
        args.out.mkdir(parents=True, exist_ok=True)
        ids = args.out / REPLACED_IDS
        ids.write_text(_tsv(ROSTER_COLUMNS, [{"analysis_id": r["analysis_id"]} for r in tables.replacements]),
                       encoding="utf-8")
        print(f"{len(tables.replacements)} replacements: {ids}. Write the Catalog Acquisition Manifest with "
              "--replacements naming it, then run again with --acquisition-manifest; no table was written.")
        return 0
    written = write(tables, args.out)
    print(f"{len(tables.roster)} in the roster: {tables.additions} additions, {len(tables.readmissions)} "
          f"re-admissions ({sum(1 for r in tables.readmissions if r['never_admitted'])} never admitted), "
          f"{len(tables.replacements)} replacements")
    for path in written.values():
        print(path)
    if not tables.resolved:
        print("NOTE: `repaired` holds what the records show (checksum, decided counts and scale); original_sd and "
              "the other scale columns are the resolver's. Derive again with --resolved after --stage resolve and "
              "--stage render.")
    return 0
