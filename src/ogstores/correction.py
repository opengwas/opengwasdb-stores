"""A same-ID correction, rehearsed in memory only (ADR 0045, 17 December amendment; #626).

An Increment Bundle may declare ``corrections``: each names an admitted
Analysis whose active row and per-Analysis sidecar rows the increment
replaces under its existing public id. This module is the first slice of
#626, and the one reader of that declaration. It checks the declaration,
history included, against the owner's conditions and ADR 0045 §4's
contract, and then folds it in memory through the increment module's one
fold. It writes nothing, and nothing publishes what it returns:
`increment.check` and `increment.fold` refuse any increment with a
``corrections`` key, so `bundle-check`, the amendment check and the increment
route do too. Publication, acceptance binding to parent and intermediate
fingerprints and manual recovery are #626's later stage, after #627's
identity guards. The physical proof is opengwas/opengwasdb#596's.

A study-count correction's reason is checked against the reviewed
sample-size-column exclusions the generator reads (#618,
``release_policy.sample_size_column_exclusions``). The caller passes that
mapping in, read by the generator's own reader, so this module takes no
dependency on Manifest Generation.

It never opens a Store (ADR 0023).
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ogstores import increment
from ogstores.bundle import EXCLUSIONS_SIDECAR, Bundle

#: The column the generator emits for a reviewed sample-size-column exclusion (#618, opengwasdb
#: ADR 0117): the durable per-ID reason a build stores no per-variant N for the Analysis.
SAMPLE_SIZE_EXCLUSION_COLUMN: str = "sample_size_column_exclusion_reason"

#: The keys of one declared correction, exactly.
DECLARATION_KEYS: tuple[str, ...] = ("analysis_id", "outcome", "reason")
#: The outcomes a correction may declare, and the `analyses.tsv` columns each may change besides
#: `analysis_index`, which every fold renumbers (ADR 0045, 17 December amendment).
OUTCOMES: dict[str, frozenset[str]] = {
    # The same Analysis, its imputation corrected: its row is unchanged; its data and evidence are not.
    "imputation_corrected": frozenset(),
    # OGS-00011's study-count N: the ID is kept and its per-variant N excluded, with its reviewed reason.
    "study_count_n_excluded": frozenset({SAMPLE_SIZE_EXCLUSION_COLUMN}),
}
#: Outcomes the correction route never carries, and where each goes instead.
REFUSED_OUTCOMES: dict[str, str] = {
    "material_change": "a change of source, Trait, selection or Build Recipe takes a new Store ID (ADR 0004)",
    "defect_removal": "a defect removal is ADR 0045 §2's drop, with a Release Erratum",
}
#: `analyses.tsv` columns whose change is a material change (ADR 0004): the source, the Trait and the
#: selection. Any other column a correction may not change is refused as unsupported.
MATERIAL_COLUMNS: frozenset[str] = frozenset({
    "source_analysis_id", "source_label", "source_file", "source_reader_capability", "source_url",
    "source_bundle_id", "downloaded_file", "checksum", "checksum_algorithm", "size_bytes", "source_genome_build",
    "analysis_label", "trait_ontology_label", "trait_ontology_id", "trait_ontology_mapping_method",
    "trait_chr", "trait_bp", "tissue", "context",
    "exclude_from_build", "inclusion_reason",
})
#: The headline sample size, which a correction keeps: it excludes per-variant N only.
HEADLINE_N_COLUMNS: frozenset[str] = frozenset({
    "sample_size", "sample_size_kind", "sample_size_scope", "n_cases", "n_controls",
})
#: Sidecars with one row per Analysis (docs/release-metadata-schema.md); others may hold several.
ONE_ROW_SIDECARS: frozenset[str] = frozenset({
    "quality_checks.tsv", "ancestry.tsv", "sd_estimation.tsv", "analysis_targets.tsv",
})
#: Sidecars whose rows are the Analysis's identity: a correction keeps them as they are.
IDENTITY_SIDECARS: frozenset[str] = frozenset({"analysis_targets.tsv"})


class CorrectionRefused(increment.IncrementError):
    """A declared correction that may not be folded as declared."""


@dataclass(frozen=True)
class Correction:
    """One validated declaration: `{analysis_id, outcome, reason}`."""

    analysis_id: str
    outcome: str
    reason: str


def declarations(inc: increment.Increment) -> tuple[list[Correction], list[str]]:
    """`inc`'s declared corrections and, when any is malformed, none and why.

    The values are read as written: an id is never coerced to a string.
    """
    where = f"increment {increment.directory_name(inc.number)}"
    value = inc.document.get(increment.CORRECTIONS_KEY)
    if not isinstance(value, list) or not value:
        return [], [f"{where}: `{increment.CORRECTIONS_KEY}` must be a non-empty list of "
                    f"{{{', '.join(DECLARATION_KEYS)}}}; it is {value!r}"]
    found: list[Correction] = []
    errors: list[str] = []
    seen: set[str] = set()
    for position, item in enumerate(value, 1):
        if not isinstance(item, dict):
            errors.append(f"{where}: each correction must be a mapping; number {position} is {item!r}")
            continue
        analysis_id, outcome, reason = (item.get(k) for k in DECLARATION_KEYS)
        name = f"{where}: correction {analysis_id!r}" if isinstance(analysis_id, str) else (
            f"{where}: correction {position}")
        problems = [f"unknown key {k!r}" for k in sorted(map(str, set(item) - set(DECLARATION_KEYS)))]
        problems += [f"missing {k!r}" for k in DECLARATION_KEYS if k not in item]
        if not isinstance(analysis_id, str) or not analysis_id.strip():
            problems.append(f"analysis_id must be a non-empty string, not {analysis_id!r}")
        elif analysis_id in seen:
            errors.append(f"{where} declares a correction of {analysis_id!r} twice")
        else:
            seen.add(analysis_id)
        if "outcome" in item and not isinstance(outcome, str):
            problems.append(f"outcome must be a string, not {outcome!r}")
        elif isinstance(outcome, str) and outcome in REFUSED_OUTCOMES:
            problems.append(f"a {outcome}: {REFUSED_OUTCOMES[outcome]}")
        elif isinstance(outcome, str) and outcome not in OUTCOMES:
            problems.append(f"outcome {outcome!r} is not one of {sorted(OUTCOMES)}")
        if "reason" in item and (not isinstance(reason, str) or not reason.strip()):
            problems.append("reason must be a non-empty string: the reviewed reason, kept for audit")
        errors += [f"{name}: {problem}" for problem in problems]
        if not problems:
            found.append(Correction(analysis_id, outcome, reason))
    return ([] if errors else found), errors


@dataclass(frozen=True)
class _Checked:
    errors: list[str]
    contract: increment._Contract | None
    declared: dict[int, list[Correction]]


def _check(b: Bundle) -> _Checked:
    """Every declaration, history included, then the contract with the well-formed ones, then history."""
    increments, problems = increment.scan(b)
    if problems:
        return _Checked(problems, None, {})
    errors: list[str] = []
    declared: dict[int, list[Correction]] = {}
    for inc in increments:
        if inc.declares_correction:
            found, malformed = declarations(inc)
            errors += malformed
            if found and inc.status != "withdrawn":
                declared[inc.number] = found
    contract = increment._contract(b, corrections={
        n: frozenset(c.analysis_id for c in found) for n, found in declared.items()
    })
    errors += contract.errors
    errors += _history_errors(b, increments, declared)
    return _Checked(errors, contract, declared)


def contract_errors(b: Bundle) -> list[str]:
    """ADR 0045 §4's contract over `b`'s increments, every well-formed correction rehearsed rather than refused.

    Every declaration is held to its exact shape first, history included, and
    only a well-formed one spares its ids §2's refusal or supersedes an
    earlier row. A published increment's active rows must still carry its
    own sidecar evidence. Never a publication check: `increment.check` still
    refuses each declared correction.
    """
    return _check(b).errors


def errors(b: Bundle, number: int, *,
           reviewed_sample_size_exclusions: Mapping[str, str] | None = None) -> list[str]:
    """Why increment `number`'s declared correction may not be rehearsed; empty when it may."""
    checked = _check(b)
    found = list(checked.errors)
    if checked.contract is None:
        return found
    inc = increment.get(b, number)
    where = f"increment {increment.directory_name(number)}"
    if not inc.declares_correction:
        found.append(f"{where} declares no correction")
    if not inc.is_open:
        found.append(f"{where} is {inc.status!r}; only an open increment is rehearsed")
    contract = checked.contract
    current = {r.get("analysis_id", ""): r for r in contract.rows if r.get("analysis_id", "") in contract.admitted}
    try:
        _, rows = inc.rows()
    except increment.IncrementError as exc:
        return [*found, f"{where}: {exc}"]
    replacements: dict[str, dict[str, str]] = {}
    for r in rows:
        replacements.setdefault(r.get("analysis_id", ""), r)
    replaced: set[str] = set()
    for declared in checked.declared.get(number, []):
        analysis_id = declared.analysis_id
        name = f"{where}: correction {analysis_id!r}"
        before, after = current.get(analysis_id), replacements.get(analysis_id)
        if before is None:
            found.append(f"{name} is not an admitted Analysis of the bundle; a correction replaces one under "
                         "its own id, and never adds or re-admits one")
            continue
        if after is None:
            found.append(f"{name} carries no replacement row")
            continue
        if increment._excluded(after, 0):
            found.append(f"{name} would exclude it: a removal is ADR 0045 §2's drop, with a Release Erratum "
                         "for a defect")
            continue
        replaced.add(analysis_id)
        found += _row_errors(name, declared, contract.header, before, after, reviewed_sample_size_exclusions)
    found += _sidecar_errors(b, inc, where, [r.get("analysis_id", "") for r in rows], replaced)
    return list(dict.fromkeys(found))


def _row_errors(name: str, declared: Correction, header: list[str], before: Mapping[str, str],
                after: Mapping[str, str], reviewed: Mapping[str, str] | None) -> list[str]:
    """A replacement row changes only what its outcome may."""
    found: list[str] = []
    permitted = OUTCOMES[declared.outcome]
    for column in header:
        if column == "analysis_index" or column in permitted or before.get(column) == after.get(column):
            continue
        if column in MATERIAL_COLUMNS:
            found.append(f"{name} changes {column}, a material change: a new Store ID (ADR 0004)")
        elif column in HEADLINE_N_COLUMNS:
            found.append(f"{name} changes {column}: a correction keeps the headline sample size and excludes "
                         "per-variant N only")
        else:
            found.append(f"{name} changes {column}, which no correction outcome changes")
    if declared.outcome != "study_count_n_excluded":
        return found
    if SAMPLE_SIZE_EXCLUSION_COLUMN not in header:
        found.append(
            f"{name}: the bundle has no {SAMPLE_SIZE_EXCLUSION_COLUMN} column; regenerate the bundle from its "
            "reviewed inputs (release_policy.sample_size_column_exclusions), so the generator emits that column, "
            "before a study-count correction. A rehearsal never adds a column"
        )
        return found
    value = after.get(SAMPLE_SIZE_EXCLUSION_COLUMN) or ""
    if not value.strip():
        found.append(f"{name}: study-count N remains; its row carries no {SAMPLE_SIZE_EXCLUSION_COLUMN}")
    elif reviewed is None or declared.analysis_id not in reviewed:
        found.append(
            f"{name}: {declared.analysis_id!r} has no independently reviewed sample-size-column exclusion; pass the "
            "reviewed mapping the generator reads (release_policy.sample_size_column_exclusions)"
        )
    elif value != reviewed[declared.analysis_id]:
        found.append(f"{name}: {SAMPLE_SIZE_EXCLUSION_COLUMN} {value!r} is not its independently reviewed reason "
                     f"{reviewed[declared.analysis_id]!r}")
    return found


def _sidecar(path: Path) -> tuple[list[str], list[list[str]]] | None:
    """A sidecar's header and rows, or `None` when it names no `analysis_id`."""
    header, body = increment._read_table(path)
    return (header, body) if "analysis_id" in header else None


def _rows_for(table: tuple[list[str], list[list[str]]] | None, analysis_id: str) -> list[list[str]]:
    if table is None:
        return []
    header, body = table
    at = header.index("analysis_id")
    return [r for r in body if r[at] == analysis_id]


def _folded_sidecars(root: Path) -> dict[str, Path]:
    directory = root / increment.SIDECARS_DIRNAME
    if not directory.is_dir():
        return {}
    return {p.name: p for p in sorted(directory.glob("*.tsv")) if p.name not in increment.INCREMENT_LOCAL_SIDECARS}


def _sidecar_errors(b: Bundle, inc: increment.Increment, where: str, own: list[str], replaced: set[str]) -> list[str]:
    """The increment's sidecars name only its own rows, once where the schema says once; replacements agree by id."""
    found: list[str] = []
    carried: dict[str, tuple[list[str], list[list[str]]] | None] = {}
    try:
        for name, path in _folded_sidecars(inc.root).items():
            table = carried[name] = _sidecar(path)
            if table is None:
                if replaced:
                    found.append(f"{where}: sidecars/{name} names no analysis_id, so it cannot agree by id")
                continue
            header, body = table
            ids = [r[header.index("analysis_id")] for r in body]
            found += [f"{where}: sidecars/{name} names {a!r}, which is not one of its rows"
                      for a in dict.fromkeys(ids) if a not in own]
            if name in ONE_ROW_SIDECARS:
                found += [f"{where}: sidecars/{name} has two rows for {a!r}; it holds one per Analysis"
                          for a in dict.fromkeys(ids) if ids.count(a) > 1]
            if name == Path(EXCLUSIONS_SIDECAR).name:
                found += [f"{where}: an active replacement carries no exclusion: {a!r}" for a in sorted(replaced)
                          if a in ids]
        for name, path in _folded_sidecars(b.root).items():
            table = _sidecar(path)
            if table is None:
                continue
            for analysis_id in sorted(replaced):
                before, after = _rows_for(table, analysis_id), _rows_for(carried.get(name), analysis_id)
                if before and not after:
                    found.append(f"{where}: sidecars/{name} has no row for replaced {analysis_id!r}: a "
                                 "replacement takes its own sidecar rows")
                if name in IDENTITY_SIDECARS and before != after:
                    found.append(f"{where}: correction {analysis_id!r} changes its row in sidecars/{name}, its "
                                 "identity: a new Store ID (ADR 0004)")
                if before and after and "source_analysis_id" in table[0]:
                    at = table[0].index("source_analysis_id")
                    if {r[at] for r in before} != {r[at] for r in after}:
                        found.append(f"{where}: correction {analysis_id!r} changes source_analysis_id in "
                                     f"sidecars/{name}, a material change: a new Store ID (ADR 0004)")
    except increment.IncrementError as exc:
        found.append(f"{where}: {exc}")
    return found


def _history_errors(b: Bundle, increments: list[increment.Increment],
                    declared: Mapping[int, list[Correction]]) -> list[str]:
    """Each published increment's active rows still carry its own sidecar evidence in the bundle.

    A row a later published correction replaced, or a later published
    increment dropped, is history: it is not looked for.
    """
    published = [inc for inc in increments if inc.status == "published"]
    found: list[str] = []
    try:
        bundle_sidecars = {name: _sidecar(path) for name, path in _folded_sidecars(b.root).items()}
        for inc in published:
            later = [other for other in published if other.number > inc.number]
            retired = {c.analysis_id for other in later for c in declared.get(other.number, [])}
            retired |= {a for other in later for a in other.drop_ids}
            _, rows = inc.rows()
            active = [r.get("analysis_id", "") for r in rows if r.get("analysis_id", "") not in retired]
            for name, path in _folded_sidecars(inc.root).items():
                own = _sidecar(path)
                if own is None:
                    continue
                for analysis_id in active:
                    if _rows_for(bundle_sidecars.get(name), analysis_id) != _rows_for(own, analysis_id):
                        found.append(
                            f"active {analysis_id!r} in sidecars/{name} is not increment "
                            f"{increment.directory_name(inc.number)}'s evidence: it changed after it was folded"
                        )
    except increment.IncrementError as exc:
        found.append(str(exc))
    return found


def _snapshot(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_file():
            digest.update(path.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def rehearse(b: Bundle, number: int, *,
             reviewed_sample_size_exclusions: Mapping[str, str] | None = None) -> dict[str, str]:
    """The bundle files increment `number`'s declared correction would fold into; nothing is written.

    `reviewed_sample_size_exclusions` is the reviewed `analysis_id -> reason`
    mapping the generator reads, needed only for a study-count correction.
    Raises `CorrectionRefused` naming every condition it fails, or when the
    bundle changes between the check and the fold.
    """
    before = _snapshot(b.root)
    found = errors(b, number, reviewed_sample_size_exclusions=reviewed_sample_size_exclusions)
    if found:
        raise CorrectionRefused(f"{b.store_id}: " + "; ".join(found))
    replaced = frozenset(c.analysis_id for c in _check(b).declared.get(number, []))
    try:
        texts = increment._fold(b, increment.get(b, number), replaced)
    except increment.IncrementError as exc:
        raise CorrectionRefused(f"{b.store_id}: {exc}") from exc
    if _snapshot(b.root) != before:
        raise CorrectionRefused(f"{b.store_id}: the bundle changed while increment {number} was rehearsed")
    return texts


__all__ = [
    "DECLARATION_KEYS", "HEADLINE_N_COLUMNS", "IDENTITY_SIDECARS", "MATERIAL_COLUMNS", "ONE_ROW_SIDECARS",
    "OUTCOMES", "REFUSED_OUTCOMES", "SAMPLE_SIZE_EXCLUSION_COLUMN", "Correction", "CorrectionRefused",
    "contract_errors", "declarations", "errors", "rehearse",
]
