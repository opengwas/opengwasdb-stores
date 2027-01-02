"""An Increment's drops, from the owner's reviewed exclusions of published rows (ADR 0045 §2, #647).

``release_policy.reviewed_exclusions`` is the owner's list of Analyses that must not be in the
release, each with the review that decided it and why (#643). Generation excludes such an Analysis
when it renders it; an Analysis the Store has already published needs an Increment's drop instead.
So ``generate-candidate --increment`` drops each one the folded Store admits, with
``reviewed_exclusion: <reason> (<source>)`` as its reason, the words rendering gives an excluded
row. Every such drop removes a defect from a published release, so it is ``defect: true`` and
the Increment needs its Release Erratum.

``--drops`` narrows that to a reviewed table (``analysis_id``, ``reason``): every row must be a
reviewed exclusion of an admitted Analysis, with the exclusion's own reason. An excluded published
Analysis the table leaves out is reported, never passed over: on standard error, and in
``excluded-not-dropped.tsv`` beside the rendered increment.

The owner may change the exclusions after the render. So the Increment carries what it was
rendered under: ``sidecars/reviewed_exclusion_configs.tsv``, every release config it consulted,
whether or not one gave an exclusion it met, and ``sidecars/reviewed_exclusions.tsv``, each
reviewed exclusion of an admitted Analysis, the release config that gave it, and whether the
Increment drops it or keeps it. generate-candidate always writes the first; an Increment with
neither, which it did not render, has nothing to compare.
``emit``, ``bundle-check`` and ``publish-increment`` hold an open Increment to the configs as
they are now (``reviewed_drop_errors``). A withdrawn or changed exclusion, or a new one of an
admitted Analysis, refuses until the Increment is rendered again.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Collection, Mapping, Sequence

from manifest_generation.p_value_tests import ReviewedValue
from ogstores import record_files

DROPS_COLUMNS = ("analysis_id", "reason")
REPORT_COLUMNS = ("analysis_id", "reason", "source")
REPORT_FILE = "excluded-not-dropped.tsv"
#: The Increment's record of the reviewed exclusions it was rendered under (increment-local, never folded).
SIDECAR = "reviewed_exclusions.tsv"
SIDECAR_COLUMNS = ("analysis_id", "reason", "source", "dropped", "release_config")
#: Every release config the render consulted for reviewed exclusions, matched or not (#647 review 2).
CONFIGS_SIDECAR = "reviewed_exclusion_configs.tsv"
CONFIGS_COLUMNS = ("release_config",)
#: A drop's reason when a reviewed exclusion made it (`drop_reason`).
REASON_PREFIX = "reviewed_exclusion: "


class DropsError(ValueError):
    """The drops cannot be declared as given."""


@dataclass(frozen=True)
class Drops:
    """What the Increment drops, and the excluded published Analyses it keeps."""

    drops: tuple[dict[str, Any], ...]
    kept: tuple[tuple[str, ReviewedValue], ...]


def drop_reason(excluded: ReviewedValue) -> str:
    """A drop's reason: rendering's words for the same exclusion."""
    return f"{REASON_PREFIX}{excluded.reason} ({excluded.value})"


def merged_exclusions(tables: Sequence[Mapping[str, ReviewedValue]]) -> dict[str, ReviewedValue]:
    """One set of reviewed exclusions from every release config the Increment reads; a disagreement refuses."""
    merged: dict[str, ReviewedValue] = {}
    for table in tables:
        for analysis_id, excluded in table.items():
            if merged.setdefault(analysis_id, excluded) != excluded:
                raise DropsError(f"{analysis_id}: two release configs give it different reviewed exclusions")
    return merged


def read_drops_table(path: Path) -> dict[str, str]:
    with Path(path).open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        if tuple(reader.fieldnames or ()) != DROPS_COLUMNS:
            raise DropsError(f"--drops {path}: expected exactly the columns {', '.join(DROPS_COLUMNS)}")
        table: dict[str, str] = {}
        for number, row in enumerate(reader, 2):
            analysis_id, reason = (row["analysis_id"] or "").strip(), (row["reason"] or "").strip()
            if not analysis_id or not reason:
                raise DropsError(f"--drops {path}:{number}: analysis_id and reason must be non-empty")
            if analysis_id in table:
                raise DropsError(f"--drops {path}:{number}: {analysis_id} is listed twice")
            table[analysis_id] = reason
    return table


def reviewed_drops(
    exclusions: Mapping[str, ReviewedValue], admitted: Collection[str], table: Path | None = None,
) -> Drops:
    """The drops: every reviewed exclusion of an admitted Analysis, or exactly `table`'s, which must agree."""
    published = {a: e for a, e in sorted(exclusions.items()) if a in admitted}
    chosen = list(published)
    if table is not None:
        given = read_drops_table(table)
        problems = []
        for analysis_id, reason in given.items():
            if analysis_id not in exclusions:
                problems.append(f"{analysis_id} is not a reviewed exclusion")
            elif analysis_id not in published:
                problems.append(f"{analysis_id} is not admitted in the Store, so there is nothing to drop")
            elif reason != published[analysis_id].reason:
                problems.append(f"{analysis_id}'s reason is not its reviewed exclusion's, "
                                f"{published[analysis_id].reason!r}")
        if problems:
            raise DropsError(f"--drops {table} does not agree with release_policy.reviewed_exclusions: "
                             + "; ".join(problems[:10]))
        chosen = [a for a in published if a in given]
    return Drops(
        drops=tuple({"analysis_id": a, "reason": drop_reason(published[a]), "defect": True} for a in chosen),
        kept=tuple((a, e) for a, e in published.items() if a not in chosen),
    )


def write_report(drops: Drops, path: Path) -> None:
    """``excluded-not-dropped.tsv``: each excluded published Analysis the Increment keeps; removed when none."""
    if not drops.kept:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\t".join(REPORT_COLUMNS) + "\n" + "".join(
        f"{a}\t{e.reason}\t{e.value}\n" for a, e in drops.kept), encoding="utf-8")


def sidecar_text(drops: Drops, exclusions: Mapping[str, ReviewedValue], configs: Mapping[str, str]) -> str:
    """``sidecars/reviewed_exclusions.tsv``: every reviewed exclusion of an admitted Analysis the render met.

    ``configs`` names, for each Analysis, the release config that gave its exclusion, as
    ``reviewed_drop_errors`` reads it again. Empty when the render met none.
    """
    dropped = {d["analysis_id"] for d in drops.drops}
    ids = sorted(dropped | {a for a, _ in drops.kept})
    if not ids:
        return ""
    lines = ["\t".join(SIDECAR_COLUMNS)]
    for analysis_id in ids:
        excluded = exclusions[analysis_id]
        lines.append("\t".join((analysis_id, excluded.reason, excluded.value,
                                "true" if analysis_id in dropped else "false", configs[analysis_id])))
    return "\n".join(lines) + "\n"


def configs_text(configs: Sequence[str]) -> str:
    """``sidecars/reviewed_exclusion_configs.tsv``: each release config consulted, always written."""
    return "\n".join((*CONFIGS_COLUMNS, *sorted(set(configs)))) + "\n"


def _admitted_before(b: Any, number: int) -> set[str]:
    """The Analyses the Store admitted before Increment `number`: its own rows, earlier Increments folded in."""
    from ogstores import bundle as bundle_module, increment as increment_module

    admitted = set(bundle_module.membership_ids(b)[0])
    for inc in increment_module.load(b):
        if inc.number >= number or inc.status == "withdrawn":
            continue
        admitted -= set(inc.drop_ids)
        rows = inc.rows()[1]
        added = {row["analysis_id"] for row in rows if row.get("exclude_from_build") != "true"}
        admitted = (admitted - {row["analysis_id"] for row in rows}) | added
    return admitted


def consulted_configs(inc: Any) -> list[str]:
    """The release configs an Increment's drops were rendered under: both sidecars' (#647)."""
    names: set[str] = set()
    for name, column in ((CONFIGS_SIDECAR, "release_config"), (SIDECAR, "release_config")):
        path = record_files.stored(inc.root / "sidecars" / name)
        if path.is_file():
            with record_files.open_text(path) as handle:
                names |= {row.get(column) or "" for row in csv.DictReader(handle, delimiter="\t")}
    return sorted(n for n in names if n)


def held_files(inc: Any, *, repo_root: Path | None = None) -> dict[str, str]:
    """What ``reviewed_drop_errors`` judged, by sha256: each consulted config and its exclusions table.

    The publication gate hands these to the publisher, which holds them again under its lock
    before the marker (#647 review 2): staging takes hours, and the owner may decide meanwhile.
    """
    import hashlib

    from manifest_generation import REPO_ROOT
    from manifest_generation.candidate_workflow import load_candidate_configuration

    root = REPO_ROOT if repo_root is None else repo_root
    held: dict[str, str] = {}
    for config in consulted_configs(inc):
        named = Path(config) if Path(config).is_absolute() else root / config
        files = [named, load_candidate_configuration(named, root).reviewed_exclusions_path]
        for file in (Path(f).resolve() for f in files if f is not None):
            held[str(file)] = hashlib.sha256(file.read_bytes()).hexdigest()
    return held


def reviewed_drop_errors(b: Any, inc: Any, *, repo_root: Path | None = None) -> list[str]:
    """Why an open Increment's drops and kept exclusions no longer match the owner's reviewed exclusions (#647).

    The Increment's ``sidecars/reviewed_exclusions.tsv`` says what it was rendered under. Each
    release config it names is loaded as it is now. A drop or a kept exclusion whose exclusion
    has been withdrawn or changed, a drop the record does not name, and a reviewed exclusion of
    an Analysis the Store admitted before this Increment that the record does not name, each
    refuse: the Increment must be rendered again. Nothing to compare for an Increment with no
    reviewed-exclusion drops and no record.
    """
    from manifest_generation import REPO_ROOT
    from manifest_generation.candidate_workflow import load_candidate_configuration

    root = REPO_ROOT if repo_root is None else repo_root
    declared = {d.get("analysis_id"): d for d in inc.document.get("drops") or () if isinstance(d, Mapping)}
    by_exclusion = sorted(a for a, d in declared.items() if str(d.get("reason") or "").startswith(REASON_PREFIX))
    path = record_files.stored(inc.root / "sidecars" / SIDECAR)
    again = "render the Increment again before it is emitted, checked or published"
    consulted_path = record_files.stored(inc.root / "sidecars" / CONFIGS_SIDECAR)
    consulted: set[str] = set()
    if consulted_path.is_file():
        with record_files.open_text(consulted_path) as handle:
            reader = csv.DictReader(handle, delimiter="\t")
            if tuple(reader.fieldnames or ()) != CONFIGS_COLUMNS:
                return [f"sidecars/{CONFIGS_SIDECAR}'s header is not {list(CONFIGS_COLUMNS)}"]
            consulted = {row["release_config"] for row in reader if row["release_config"]}
    elif path.is_file() or by_exclusion:
        return [f"carries no sidecars/{CONFIGS_SIDECAR} naming the release configs its drops were rendered under, "
                f"so they cannot be held to the current ones; {again}"]
    else:
        return []  # not rendered by generate-candidate --increment, which always writes the record
    recorded: dict[str, dict[str, str]] = {}
    if path.is_file():
        with record_files.open_text(path) as handle:
            reader = csv.DictReader(handle, delimiter="\t")
            if tuple(reader.fieldnames or ()) != SIDECAR_COLUMNS:
                return [f"sidecars/{SIDECAR}'s header is not {list(SIDECAR_COLUMNS)}"]
            recorded = {row["analysis_id"]: row for row in reader}
    if missing := sorted({row["release_config"] for row in recorded.values()} - consulted) if consulted_path.is_file() else []:
        return [f"sidecars/{SIDECAR} names release configs sidecars/{CONFIGS_SIDECAR} does not: {', '.join(missing)}"]
    errors: list[str] = []
    tables = []
    for config in sorted({row["release_config"] for row in recorded.values()} | consulted):
        named = Path(config)
        try:
            tables.append(load_candidate_configuration(named if named.is_absolute() else root / named,
                                                       root).reviewed_exclusions)
        except Exception as exc:  # a config that cannot be loaded cannot be compared: said, never skipped
            errors.append(f"sidecars/{SIDECAR} names the release config {config}, which cannot be loaded ({exc})")
    if errors:
        return errors
    try:
        current = merged_exclusions(tables)
    except DropsError as exc:
        return [str(exc)]
    for analysis_id, row in sorted(recorded.items()):
        now = current.get(analysis_id)
        dropped = row["dropped"] == "true"
        what = "drops" if dropped else "reported as excluded but not dropped"
        if row["dropped"] not in ("true", "false"):
            errors.append(f"sidecars/{SIDECAR}: {analysis_id}'s `dropped` is {row['dropped']!r}, not true or false")
        elif now is None:
            errors.append(f"{what} {analysis_id} for the reviewed exclusion {row['reason']!r} ({row['source']}), "
                          f"which {row['release_config']} no longer gives: the owner withdrew it; {again}")
        elif (now.reason, now.value) != (row["reason"], row["source"]):
            errors.append(f"{what} {analysis_id} for the reviewed exclusion {row['reason']!r} ({row['source']}), "
                          f"which {row['release_config']} now gives as {now.reason!r} ({now.value}); {again}")
        elif dropped and declared.get(analysis_id, {}).get("reason") != drop_reason(now):
            errors.append(f"sidecars/{SIDECAR} records {analysis_id} as dropped, and the declaration does not drop "
                          f"it for {drop_reason(now)!r}; {again}")
    for analysis_id in by_exclusion:
        if recorded.get(analysis_id, {}).get("dropped") != "true":
            errors.append(f"drops {analysis_id} as a reviewed exclusion that sidecars/{SIDECAR} does not record; {again}")
    try:
        admitted = _admitted_before(b, inc.number)
    except Exception as exc:  # the contract reports an Increment it cannot read
        return [*errors, f"the Analyses the Store admitted before this Increment cannot be read ({exc})"]
    for analysis_id in sorted(set(current) & admitted - set(recorded)):
        errors.append(f"the owner now excludes the published {analysis_id} ({current[analysis_id].reason!r}), which "
                      f"this Increment neither drops nor reports; {again}")
    return errors
