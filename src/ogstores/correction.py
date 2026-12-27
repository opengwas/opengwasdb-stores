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

import csv
import hashlib
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ogstores import bundle as bundle_module
from ogstores import increment
from ogstores.bundle import EXCLUSIONS_SIDECAR, Bundle
# The publication side owns the third outcome's name; the rehearsal only refuses it.
from ogstores.correction_review import EFFECT_SCALE_CORRECTED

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
#: Outcomes an Increment's correction never carries, and where each goes instead.
REFUSED_OUTCOMES: dict[str, str] = {
    "material_change": "a change of source, Trait, selection or Build Recipe takes a new Store ID (ADR 0004)",
    "defect_removal": "a defect removal is ADR 0045 §2's drop, with a Release Erratum",
    EFFECT_SCALE_CORRECTED: "an effect-scale correction is its own release: `opengwasdb rescale-effects` makes it "
                            "and `publish-correction` publishes it, never an Increment (ADR 0046 §10)",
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
    """Every declaration, history included, then the contract with the well-formed ones, then history.

    A withdrawn increment's well-formed declaration is audited history: the
    ids it names and its rows actually carry, and the ordinary adds it
    carried that a later verified ordinary publication admitted
    (`_admitted_later`), are spared only §2's collision check (`withdrawn`),
    so a later increment can be opened (ADR 0045 §3). It is never rehearsed,
    replaces nothing and supersedes nothing.
    """
    increments, problems = increment.scan(b)
    if problems:
        return _Checked(problems, None, {})
    errors: list[str] = []
    declared: dict[int, list[Correction]] = {}
    withdrawn: dict[int, frozenset[str]] = {}
    for inc in increments:
        if inc.declares_correction:
            found, malformed = declarations(inc)
            errors += malformed
            if found and inc.status == "withdrawn":
                carried = frozenset(_row_ids(inc))
                withdrawn[inc.number] = (frozenset(c.analysis_id for c in found) & carried) | _admitted_later(
                    b, increments, inc.number, carried)
            elif found:
                declared[inc.number] = found
    by_number = {inc.number: inc for inc in increments}
    for number in declared:
        errors += _mixture_errors(by_number[number], declared[number])
    replacing, identity = _replacements(increments, declared)
    errors += identity
    contract = increment._contract(b, corrections=replacing, withdrawn=withdrawn)
    errors += contract.errors
    errors += _history_errors(b, increments, replacing)
    return _Checked(errors, contract, declared)


def _admitted_later(b: Bundle, increments: list[increment.Increment], number: int,
                    carried: frozenset[str]) -> frozenset[str]:
    """The ids withdrawn increment `number` carried that the bundle holds only from a later ordinary publication.

    Withdrawal is the remedy for a mixture, so its ordinary new add stays
    free once a later published increment admits or refuses that id. The admission is
    proved here: the later increment declares no correction, and the
    bundle's one row for the id is that increment's row, apart from
    `analysis_index` and, after a later published drop, its two exclusion
    columns. An id the bundle held before, or holds by any other row, frees nothing.
    """
    try:
        header, body = increment._read_table(b.analyses_path)
    except (increment.IncrementError, OSError):
        return frozenset()
    held: dict[str, list[dict[str, str]]] = {}
    for values in body:
        held.setdefault(dict(zip(header, values)).get("analysis_id", ""), []).append(dict(zip(header, values)))
    published = [inc for inc in increments if inc.status == "published"]
    freed: set[str] = set()
    for later in (inc for inc in published if inc.number > number and not inc.declares_correction):
        try:
            rows = {r.get("analysis_id", ""): r for r in later.rows()[1]} if later.adds_rows else {}
        except increment.IncrementError:
            continue
        for analysis_id in carried & rows.keys():
            found = held.get(analysis_id) or []
            dropped = any(analysis_id in inc.drop_ids for inc in published if inc.number > later.number)
            ignored = {"analysis_index", *(("exclude_from_build", "inclusion_reason") if dropped else ())}
            if len(found) == 1 and all(found[0].get(k) == v for k, v in rows[analysis_id].items() if k not in ignored):
                freed.add(analysis_id)
    return frozenset(freed)


def _row_ids(inc: increment.Increment) -> list[str]:
    try:
        return [r.get("analysis_id", "") for r in inc.rows()[1]] if inc.adds_rows else []
    except increment.IncrementError:
        return []


def _mixture_errors(inc: increment.Increment, declared: list[Correction]) -> list[str]:
    """A correction carries its declared replacements and nothing else: no ordinary add, replace or drop."""
    where = f"increment {increment.directory_name(inc.number)}"
    names = {c.analysis_id for c in declared}
    found = [f"{where} carries only its declared replacements: {a!r} is an ordinary add, or an undeclared "
             "replace, and belongs in an increment of its own" for a in dict.fromkeys(_row_ids(inc)) if a not in names]
    found += [f"{where} carries no drops: {a!r} is an ordinary drop, and belongs in an increment of its own"
              for a in inc.drop_ids]
    return found


@dataclass(frozen=True)
class _Evidence:
    """One version of an Analysis: its `analyses.tsv` row and its rows in each folded sidecar."""

    row: Mapping[str, str]
    tables: Mapping[str, tuple[list[str], list[list[str]]] | None]


def _tables(root: Path) -> dict[str, tuple[list[str], list[list[str]]] | None]:
    return {name: _sidecar(path) for name, path in increment._sidecar_paths(root).items()}


def _replacements(increments: list[increment.Increment],
                  declared: Mapping[int, list[Correction]]) -> tuple[dict[int, frozenset[str]], list[str]]:
    """The ids each declaring increment actually replaces, and why a published one may not supersede.

    Supersession is never read from a declaration alone: an id counts only
    when the increment carries its replacement row, and, for a published
    increment, when that replacement is the same underlying Analysis as the
    earlier published increment's retained evidence. A predecessor that is
    the bundle's own row is checked when it is rehearsed; its immutable
    original is the publication stage's (#626's later stage).
    """
    replacing: dict[int, frozenset[str]] = {}
    found: list[str] = []
    held: dict[str, increment.Increment] = {}
    for inc in increments:
        if inc.status == "withdrawn":
            continue
        rows: dict[str, Mapping[str, str]] = {}
        try:
            rows = {r.get("analysis_id", ""): r for r in inc.rows()[1]} if inc.adds_rows else {}
        except increment.IncrementError:
            pass
        names = [c.analysis_id for c in declared.get(inc.number, [])]
        ids = {a for a in names if a in rows}
        if inc.status == "published":
            try:
                carried = _tables(inc.root)
                for analysis_id in sorted(ids):
                    predecessor = held.get(analysis_id)
                    if predecessor is None:
                        continue
                    before_rows = {r.get("analysis_id", ""): r for r in predecessor.rows()[1]}
                    problems = _identity_errors(
                        f"increment {increment.directory_name(inc.number)}: correction {analysis_id!r}",
                        analysis_id, _Evidence(before_rows[analysis_id], _tables(predecessor.root)),
                        _Evidence(rows[analysis_id], carried))
                    if problems:
                        found += problems
                        ids.discard(analysis_id)
            except increment.IncrementError as exc:
                found.append(str(exc))
                ids = set()
            for analysis_id in rows:
                held[analysis_id] = inc
        if names:
            replacing[inc.number] = frozenset(ids)
    return replacing, found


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
    found += _sidecar_errors(b, inc, where, [r.get("analysis_id", "") for r in rows],
                             {a: (current[a], replacements[a]) for a in replaced})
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
            continue  # judged by `_identity_errors`, with the sidecars
        if column in HEADLINE_N_COLUMNS:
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
    key = reviewed_key(after)
    previous, value = before.get(SAMPLE_SIZE_EXCLUSION_COLUMN) or "", after.get(SAMPLE_SIZE_EXCLUSION_COLUMN) or ""
    if not value.strip():
        found.append(f"{name}: study-count N remains; its row carries no {SAMPLE_SIZE_EXCLUSION_COLUMN}")
    elif previous and previous != value:
        found.append(f"{name} would replace its existing {SAMPLE_SIZE_EXCLUSION_COLUMN} {previous!r}: a reviewed "
                     "exclusion, a fraction one included, stands whatever a correction does")
    elif reviewed is None or key not in reviewed:
        found.append(
            f"{name}: {key!r} has no independently reviewed sample-size-column exclusion; pass the "
            "reviewed mapping the generator reads (release_policy.sample_size_column_exclusions)"
        )
    elif value != reviewed[key]:
        found.append(f"{name}: {SAMPLE_SIZE_EXCLUSION_COLUMN} {value!r} is not its independently reviewed reason "
                     f"{reviewed[key]!r}")
    if reviewed is not None and key in reviewed and declared.reason != reviewed[key]:
        found.append(f"{name} declares the reason {declared.reason!r}, not its independently reviewed reason "
                     f"{reviewed[key]!r}: the declaration and the row record the same reviewed reason")
    return found


def reviewed_key(row: Mapping[str, str]) -> str:
    """The id the generator looks a reviewed sample-size-column exclusion up by.

    The generator keys `release_policy.sample_size_column_exclusions` by the
    upstream `source_analysis_id` (`candidate_workflow._analyses_row`); a row
    without one falls back to its public `analysis_id`.
    """
    return row.get("source_analysis_id") or row.get("analysis_id", "")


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


def _identity_errors(name: str, analysis_id: str, before: _Evidence, after: _Evidence) -> list[str]:
    """`after` is the same underlying Analysis as `before`: its source, Trait, selection and targets.

    The source identity is the manifest's `source_analysis_id` where the row
    carries one, else every one the predecessor's sidecars record, in any
    sidecar: a replacement's sidecar row is checked whether or not the
    predecessor had a row in that same sidecar.
    """
    found = [f"{name} changes {column}, a material change: a new Store ID (ADR 0004)"
             for column in sorted(MATERIAL_COLUMNS)
             if column in after.row and before.row.get(column) != after.row.get(column)]
    for table in sorted(IDENTITY_SIDECARS):
        if _rows_for(before.tables.get(table), analysis_id) != _rows_for(after.tables.get(table), analysis_id):
            found.append(f"{name} changes its row in sidecars/{table}, its identity: a new Store ID (ADR 0004)")
    expected = {before.row["source_analysis_id"]} if before.row.get("source_analysis_id") else {
        value for table in before.tables.values() for value in _source_ids(table, analysis_id)
    }
    for table_name, table in sorted(after.tables.items()):
        carried = _source_ids(table, analysis_id)
        if not carried or carried <= expected:
            continue
        if expected:
            found.append(f"{name} changes source_analysis_id in sidecars/{table_name}, a material change: a new "
                         "Store ID (ADR 0004)")
        else:
            found.append(f"{name} carries {sorted(carried)} in sidecars/{table_name}, but its source_analysis_id "
                         "cannot be checked against its predecessor, which records none")
    return found


def _source_ids(table: tuple[list[str], list[list[str]]] | None, analysis_id: str) -> set[str]:
    if table is None or "source_analysis_id" not in table[0]:
        return set()
    at = table[0].index("source_analysis_id")
    return {r[at] for r in _rows_for(table, analysis_id) if r[at]}


def _sidecar_errors(b: Bundle, inc: increment.Increment, where: str, own: list[str],
                    replaced: Mapping[str, tuple[Mapping[str, str], Mapping[str, str]]]) -> list[str]:
    """The increment's sidecars name only its own rows, once where the schema says once; replacements agree by id."""
    found: list[str] = []
    try:
        carried = _tables(inc.root)
        for name, table in carried.items():
            if table is None:
                if replaced:
                    found.append(f"{where}: sidecars/{name} names no analysis_id, so it cannot agree by id")
                continue
            header, body = table
            ids = [r[header.index("analysis_id")] for r in body]
            found += [f"{where}: sidecars/{name} names {a!r}, which is not one of its rows"
                      for a in dict.fromkeys(ids) if a not in own]
            if name in increment.ONE_ROW_SIDECARS:
                found += [f"{where}: sidecars/{name} has two rows for {a!r}; it holds one per Analysis"
                          for a in dict.fromkeys(ids) if ids.count(a) > 1]
            if name == Path(EXCLUSIONS_SIDECAR).name:
                found += [f"{where}: an active replacement carries no exclusion: {a!r}" for a in sorted(replaced)
                          if a in ids]
        held = _tables(b.root)
        for analysis_id, (before, after) in sorted(replaced.items()):
            for name, table in held.items():
                if _rows_for(table, analysis_id) and not _rows_for(carried.get(name), analysis_id):
                    found.append(f"{where}: sidecars/{name} has no row for replaced {analysis_id!r}: a "
                                 "replacement takes its own sidecar rows")
            found += _identity_errors(f"{where}: correction {analysis_id!r}", analysis_id,
                                      _Evidence(before, held), _Evidence(after, carried))
    except increment.IncrementError as exc:
        found.append(f"{where}: {exc}")
    return found


def _history_errors(b: Bundle, increments: list[increment.Increment],
                    replacing: Mapping[int, frozenset[str]]) -> list[str]:
    """Each published increment's active rows still carry its own sidecar evidence in the bundle.

    A row a later published correction actually replaced (`_replacements`),
    or a later published increment dropped, is history: it is not looked for.
    """
    published = [inc for inc in increments if inc.status == "published"]
    found: list[str] = []
    try:
        bundle_sidecars = _tables(b.root)
        for inc in published:
            later = [other for other in published if other.number > inc.number]
            retired = {a for other in later for a in replacing.get(other.number, frozenset())}
            retired |= {a for other in later for a in other.drop_ids}
            _, rows = inc.rows()
            active = [r.get("analysis_id", "") for r in rows if r.get("analysis_id", "") not in retired]
            for name, own in _tables(inc.root).items():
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


def _outcome_errors(b: Bundle, texts: Mapping[str, str], reviewed: Mapping[str, str] | None) -> list[str]:
    """The folded bundle's contract, checked on what the fold returned.

    Every active id has exactly one row and no exclusion row, a one-row
    sidecar holds one row per Analysis, and, given the reviewed mapping, every
    active opt-out of per-variant N is the reviewed one.
    """
    found: list[str] = []

    def lines(relative: str) -> list[list[str]]:
        """A folded table, read at its physical records by the strict reader; empty when it is absent."""
        text = texts.get(relative)
        if text is None:
            path = b.root / relative
            text = path.read_text(encoding="utf-8") if path.is_file() else ""
        if not text:
            return []
        try:
            header, body = bundle_module.read_sidecar_text(text)
        except (ValueError, csv.Error) as exc:
            found.append(f"the folded {relative} is not a strict TSV: {exc}")
            return []
        return [header, *body]

    for relative in sorted(texts):
        lines(relative)
    if found:
        return found
    header, *body = lines(increment.ANALYSES_FILE)
    rows = [dict(zip(header, r)) for r in body]
    active = Counter(r.get("analysis_id", "") for i, r in enumerate(rows) if not increment._excluded(r, i))
    every = Counter(r.get("analysis_id", "") for r in rows)
    for analysis_id, count in active.items():
        if count > 1:
            found.append(f"{analysis_id!r} has {count} active rows in analyses.tsv; each retained id has exactly one")
        elif every[analysis_id] > 1:
            found.append(f"{analysis_id!r} is both active and excluded in analyses.tsv; a correction never re-admits")
    one_row = {f"{increment.SIDECARS_DIRNAME}/{n}" for n in increment.ONE_ROW_SIDECARS}
    for relative in sorted(one_row | {EXCLUSIONS_SIDECAR}):
        table = lines(relative)
        if not table or "analysis_id" not in table[0]:
            continue
        at = table[0].index("analysis_id")
        ids = Counter(r[at] for r in table[1:])
        if relative == EXCLUSIONS_SIDECAR:
            found += [f"active {a!r} has an exclusion row in {relative}" for a in active if a in ids]
        else:
            found += [f"{relative} has {n} rows for {a!r}; it holds one per Analysis" for a, n in ids.items() if n > 1]
    if reviewed is not None and SAMPLE_SIZE_EXCLUSION_COLUMN in header:
        for i, r in enumerate(rows):
            analysis_id, value = r.get("analysis_id", ""), r.get(SAMPLE_SIZE_EXCLUSION_COLUMN, "")
            if value and not increment._excluded(r, i) and reviewed.get(reviewed_key(r)) != value:
                found.append(f"active {analysis_id!r} carries a {SAMPLE_SIZE_EXCLUSION_COLUMN} that is not reviewed: "
                             f"{value!r}; only the reviewed opt-outs the generator reads remain")
    return found


def rehearse(b: Bundle, number: int, *,
             reviewed_sample_size_exclusions: Mapping[str, str] | None = None) -> dict[str, str]:
    """The bundle files increment `number`'s declared correction would fold into; nothing is written.

    `reviewed_sample_size_exclusions` is the reviewed `analysis_id -> reason`
    mapping the generator reads, needed only for a study-count correction.
    The bundle is read again from its files, so eligibility, the checks and
    the fold all judge the same bytes. Raises `CorrectionRefused` naming every
    condition it fails, including the folded outcome's, or when the bundle
    changes between the check and the fold.
    """
    if b.root.name != b.store_id:
        raise CorrectionRefused(f"{b.store_id}: its bundle is not at <registry>/{b.store_id}")
    before = _snapshot(b.root)
    b = bundle_module.load(b.store_id, registry_root=b.root)
    found = errors(b, number, reviewed_sample_size_exclusions=reviewed_sample_size_exclusions)
    if found:
        raise CorrectionRefused(f"{b.store_id}: " + "; ".join(found))
    replaced = frozenset(c.analysis_id for c in _check(b).declared.get(number, []))
    try:
        texts = increment._fold(b, increment.get(b, number), replaced)
    except increment.IncrementError as exc:
        raise CorrectionRefused(f"{b.store_id}: {exc}") from exc
    found = _outcome_errors(b, texts, reviewed_sample_size_exclusions)
    if found:
        raise CorrectionRefused(f"{b.store_id}: " + "; ".join(found))
    if _snapshot(b.root) != before:
        raise CorrectionRefused(f"{b.store_id}: the bundle changed while increment {number} was rehearsed")
    return texts


__all__ = [
    "DECLARATION_KEYS", "HEADLINE_N_COLUMNS", "IDENTITY_SIDECARS", "MATERIAL_COLUMNS",
    "OUTCOMES", "REFUSED_OUTCOMES", "SAMPLE_SIZE_EXCLUSION_COLUMN", "Correction", "CorrectionRefused",
    "contract_errors", "declarations", "errors", "rehearse", "reviewed_key",
]
