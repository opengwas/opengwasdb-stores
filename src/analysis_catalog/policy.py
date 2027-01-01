"""The serving policy: which registered Store Releases the catalog lists (ADR 0039).

The catalog owns this policy, not the registry (ADR 0008): the registry records
facts about releases and this module decides what they mean for serving. The
rules apply in the order of `POLICY`, and each decision carries its reason, so
"why is this Store not in the catalog?" is answerable from the catalog itself.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from functools import cache
from math import isfinite
from pathlib import Path
from typing import Any

from ogstores import bundle as release_bundle
from ogstores import licences

from analysis_catalog import descriptions as reviewed
from analysis_catalog import ancestry_estimates as estimated
from analysis_catalog import years as dated
from analysis_catalog.columns import (
    ANALYSIS_COLUMNS, MANIFEST_COLUMNS, PHYSICAL_MANIFEST_COLUMNS, STORE_ANALYSIS_COLUMNS, STORE_COLUMNS,
)
from analysis_catalog.store_snapshot import StoreSnapshot

LISTED = "listed"
PLACEHOLDER = "placeholder"
EXCLUDED = "excluded"
REFUSED = "refused"

SERVED_POSTURES = ("public", "controlled")
UNSERVED_STATUSES = ("candidate", "accepted", "built")
RETIRED_STATUSES = ("superseded", "withdrawn")
# `check()` tolerates ':' in an analysis_id for the two legacy releases, citing this issue.
TOLERATED_ANALYSIS_ID_CITATION = "#319"



@dataclass(frozen=True)
class Rule:
    fact: str
    decision: str

    def __str__(self) -> str:
        return f"{self.fact}: {self.decision}"


# The one definition of the serving policy, in the order it applies: the first
# rule that matches decides. `decide` implements it, `catalog_meta.serving_policy`
# records it, the report quotes it, and the spec and ADR 0039 list it.
RULES: tuple[Rule, ...] = (
    Rule("bundle.check() returns errors", REFUSED),
    Rule("Trial Store Release", EXCLUDED),
    Rule("Access Posture is embargoed", EXCLUDED),
    Rule("Release Status is candidate, accepted or built", EXCLUDED),
    Rule("Release Status is superseded or withdrawn, and the Validation Record is not passed or "
         "passed_with_warnings", EXCLUDED),
    Rule("Release Status is validated, and Access Posture is neither public nor controlled", REFUSED),
    Rule("Release Status is validated, superseded or withdrawn, and observed.n_analyses is "
         "missing or not an integer", REFUSED),
    Rule("the admitted Release Manifest count differs from observed.n_analyses", REFUSED),
    Rule("an input value cannot be stored exactly, or check() tolerates ':' in an analysis_id under #319", REFUSED),
    Rule("Release Status is superseded or withdrawn", PLACEHOLDER),
    Rule("Release Status is validated", LISTED),
)
# Recorded in `catalog_meta` and hashed into the version.
POLICY: tuple[str, ...] = tuple(f"{n}. {rule}" for n, rule in enumerate(RULES, start=1))


# SQLite INTEGER is a signed 64-bit value; a larger one fails at insert.
INT64_MIN, INT64_MAX = -(2**63), 2**63 - 1


# The schema's own absence marker (the `info_score_threshold` and `maf_threshold`
# rows of docs/release-metadata-schema.md): a literal `NaN` in these two columns
# means "unavailable" and "no MAF filter", distinct from `0`, which means
# filtering was explicitly disabled. So it is NULL here. In any other numeric column `NaN` is still refused.
NAN_IS_ABSENT = frozenset({"info_score_threshold", "maf_threshold"})


class RefusedRow(ValueError):
    """A value the catalog's column type cannot hold."""


@dataclass(frozen=True)
class Decision:
    store_id: str
    decision: str
    reason: str
    # Present only for a listed or placeholder Store: its `stores` row and its
    # `analyses` rows. The rows are produced lazily, one at a time, and the
    # iterator raises `RefusedRow` on a value the columns cannot hold, so the
    # writer can drop the Store's rows and refuse it.
    store: tuple | None = None
    analyses: Iterable[tuple] = ()


def decide(bundle: release_bundle.Bundle, registry: Path, snapshot: StoreSnapshot,
           tables: licences.Tables | None = None,
           descriptions: reviewed.Descriptions | None = None,
           years: dated.Years | None = None,
           estimates: estimated.Estimates | None = None) -> Decision:
    """Apply `RULES` to one Release Bundle and its built Store's per-Analysis table.

    `tables` are the licence tables each row's licence is resolved through (#647); none, none applies.
    `descriptions` are the reviewed labels and ancestry mixtures (#696, #698). A row of theirs that no longer
    fits its Analysis raises `DescriptionTableError`, which refuses the build and not the Store.
    `years` are the year tables (#424), and a row of theirs that no longer fits raises `YearTableError`.
    `estimates` are the ancestry estimates no bundle carries (#424); they raise `AncestryEstimateError` alike.
    """
    store_id = bundle.store_id
    # `check()` first: `Bundle.trial` raises on a malformed `trial`.
    result = release_bundle.check(bundle, registry_root=registry)
    if result:
        return Decision(store_id, REFUSED, "bundle.check() failed: " + "; ".join(result))
    if bundle.trial:
        return Decision(store_id, EXCLUDED, "Trial Store Release")
    posture = bundle.release.get("access_posture")
    if posture == "embargoed":
        return Decision(store_id, EXCLUDED, "Access Posture is embargoed")
    status = bundle.status
    if status in UNSERVED_STATUSES:
        return Decision(store_id, EXCLUDED, f"Release Status is {status}, not validated")
    if status in RETIRED_STATUSES and not _was_validated(bundle):
        return Decision(store_id, EXCLUDED, "retired before validation")
    # check() admits only the six Release Statuses, so this one is `validated`
    # or retired after validation.
    if status == "validated" and posture not in SERVED_POSTURES:
        return Decision(store_id, REFUSED, f"Access Posture is {posture}; a listed Store is public or controlled")
    if status in RETIRED_STATUSES:
        return _admit(
            bundle, result, PLACEHOLDER, f"Release Status is {status}: kept as placeholder rows, not listed",
            snapshot, tables, descriptions, years, estimates,
        )
    return _admit(
        bundle, result, LISTED, f"Release Status is validated, Access Posture is {posture}", snapshot, tables,
        descriptions, years, estimates,
    )


def _was_validated(bundle: release_bundle.Bundle) -> bool:
    """Whether the release was served: it has a passing Validation Record."""
    return (bundle.validation or {}).get("status") in release_bundle.VALIDATED_RECORD_STATUSES


def _admit(
    bundle: release_bundle.Bundle,
    result: release_bundle.CheckResult,
    decision: str,
    reason: str,
    snapshot: StoreSnapshot,
    tables: licences.Tables | None = None,
    descriptions: reviewed.Descriptions | None = None,
    years: dated.Years | None = None,
    estimates: estimated.Estimates | None = None,
) -> Decision:
    """Read a Store's rows as `decision` (listed or placeholder), or refuse it.

    A placeholder passes the same count and type checks as a listed Store.
    """
    # Imported here, as bundle.py does, so importing the catalog stays cheap.
    from opengwasdb.model import analyses as opengwasdb_analyses

    store_id = bundle.store_id
    observed = _mapping((bundle.validation or {}).get("observed"))
    expected = observed.get("n_analyses")
    table = opengwasdb_analyses.read_analyses(bundle.analyses_path)
    admitted, _ = release_bundle.partition_membership(table)
    if isinstance(expected, bool) or not isinstance(expected, int):
        return Decision(store_id, REFUSED, "Validation Record has no integer observed.n_analyses")
    if len(admitted) != expected:
        return Decision(
            store_id, REFUSED,
            f"Release Manifest admits {len(admitted)} Analyses but the Validation Record's "
            f"observed.n_analyses is {expected}",
        )
    for gap in result.tolerated:
        if gap.citation == TOLERATED_ANALYSIS_ID_CITATION:
            return Decision(
                store_id, REFUSED,
                f"the Release Manifest carries {gap.detail} ({gap.count}), "
                f"tolerated by bundle.check() under {gap.citation}",
            )
    try:
        store = _store_row(bundle, observed, completion_panel(snapshot, _registered_release_id(bundle)))
        store_analyses = _parse_store_analyses(snapshot, _registered_release_id(bundle))
        notes = effect_scale_notes(bundle)
    except RefusedRow as exc:
        return Decision(store_id, REFUSED, str(exc))
    descriptions = descriptions or reviewed.Descriptions()
    descriptions.check(store_id, {
        _text(row, "analysis_id") or "": (_text(row, "analysis_label") or _text(row, "source_label"),
                                          _text(row, "assigned_ancestry"))
        for row in admitted
    })
    years = years or dated.Years()
    years.check(store_id, {_text(row, "analysis_id") or "" for row in admitted})
    shares = (estimates or estimated.Estimates()).of_bundle(store_id, bundle.analyses_path.parent, {
        _text(row, "analysis_id") or "": _text(row, "assigned_ancestry") for row in admitted})
    rows = (
        _analysis_row(bundle, row, decision == LISTED, store_analyses.get((row.get("analysis_id") or "").strip(), {}),
                      notes, tables or NO_LICENCE_TABLES, descriptions, years, shares)
        for row in admitted
    )
    return Decision(store_id, decision, reason, store=store, analyses=rows)


def _registered_release_id(bundle: release_bundle.Bundle) -> str:
    """The release the Validation Record served, for the physical-table check.

    The one reader of a record's releases, `bundle.record_release_ids`, which also names the
    Store row's `release_id`: identity and measurements cannot disagree. Every publication route
    states its release in `observed.release_id`, so a correction that carries an older
    Increment's history forward is still read as the current release (#643, #616).
    """
    return release_bundle.record_release_ids(bundle, _mapping(bundle.validation))[0]


def _parse_store_analyses(snapshot: StoreSnapshot, release_id: str | None) -> dict[str, dict[str, Any]]:
    """Parse the five #616 measurements from the versioned Store snapshot.

    A Store that predates the table, or a table that predates a column, has no
    values to carry. Every present cell goes through the same `_typed` rule as a
    Release Manifest cell; a malformed value refuses the Store rather than
    becoming a plausible-looking null.
    """
    if snapshot.error is not None:
        raise RefusedRow(snapshot.error)
    if snapshot.analyses is None:
        return {}
    if release_id is not None and snapshot.manifest is not None:
        try:
            physical_release_id = json.loads(snapshot.manifest).get("release_id")
        except (json.JSONDecodeError, AttributeError) as exc:
            raise RefusedRow("Store manifest.json is not an object with a release_id") from exc
        if not isinstance(physical_release_id, str) or not physical_release_id:
            raise RefusedRow("Store manifest.json has no release_id")
        # The path can already hold a later publication. Its measurements are
        # absent for the registered release this Catalog row represents, not
        # values to relabel under the earlier release_id (#627, #616).
        if physical_release_id != release_id:
            return {}
    measurements: dict[str, dict[str, Any]] = {}
    try:
        text = snapshot.analyses.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RefusedRow("Store analyses.tsv is not UTF-8") from exc
    for row in csv.DictReader(io.StringIO(text, newline=""), delimiter="\t"):
        analysis_id = (row.get("analysis_id") or "").strip()
        if not analysis_id:
            raise RefusedRow("Store analyses.tsv has a row without an analysis_id")
        if analysis_id in measurements:
            raise RefusedRow(f"Store analyses.tsv has duplicate analysis_id {analysis_id!r}")
        measurements[analysis_id] = {
            column: _typed(analysis_id, column, kind, row.get(column), source="Store analyses.tsv")
            for column, kind in STORE_ANALYSIS_COLUMNS.items()
        }
        for column, allowed in PHYSICAL_MANIFEST_COLUMNS.items():
            if column not in row:
                continue
            cell = (row.get(column) or "").strip()
            if cell and cell not in allowed:
                raise RefusedRow(f"Store analyses.tsv gives {analysis_id} {column} {cell!r}, not one of {sorted(allowed)}")
            measurements[analysis_id][column] = cell or None
    return measurements


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _store_facts(observed: Mapping[str, Any]) -> dict[str, Any]:
    """The #502 flags as 1, 0 or NULL and the top-hit counts as JSON, by the bundle contract's rule."""
    try:
        flags = {key: release_bundle.observed_flag(observed, key) for key in ("has_hm3", "has_rho")}
        counts = release_bundle.top_hit_counts_text(observed)
    except ValueError as exc:
        raise RefusedRow(f"Validation Record: {exc}") from exc
    return {**{key: None if flag is None else int(flag) for key, flag in flags.items()}, "n_top_hits": counts}


def _published_completion_state(bundle: release_bundle.Bundle) -> str:
    try:
        return release_bundle.published_completion_state(bundle)
    except ValueError as exc:
        raise RefusedRow(f"Validation Record: {exc}") from exc


def completion_panel(snapshot: StoreSnapshot, release_id: str | None) -> str | None:
    """The `ld_id` of the LD Panel the Store on disk was completed against, when it is this release."""
    try:
        manifest = _mapping(json.loads(snapshot.manifest or b"{}"))
    except json.JSONDecodeError as exc:
        raise RefusedRow("Store manifest.json is not JSON") from exc
    if release_id is not None and manifest.get("release_id") != release_id:
        return None
    panel = _mapping(_mapping(manifest.get("provenance")).get("completion")).get("ld_panel_id")
    # A completion not told its panel's id records the panel's digest instead, which names no row.
    return panel if isinstance(panel, str) and re.fullmatch(r"OGL-\d{5}", panel) else None


def _store_row(bundle: release_bundle.Bundle, observed: Mapping[str, Any], panel: str | None) -> tuple:
    release, validation = bundle.release, bundle.validation or {}
    environment = _mapping(validation.get("build_environment"))
    facts: dict[str, Any] = {
        "store_id": bundle.store_id,
        "label": release.get("label"),
        "description": release.get("description"),
        "status": bundle.status,
        "superseded_by": bundle.superseded_by,
        "access_posture": release.get("access_posture"),
        "layout": bundle.layout,
        # The Store users can query, from its Validation Record, never build.yaml's
        # declaration: a release that completes its own Store declares
        # `reference_completed` while its Observed-Only Store is served (#307, stores#611).
        "completion_state": _published_completion_state(bundle),
        # opengwasdb's values, stored as reported; null until opengwasdb#294.
        "reference_assembly": observed.get("reference_assembly"),
        # The release's own declaration, never the builder's report (#341):
        # opengwasdb#298 makes coverage a build input, so the bundle states it
        # and the Validation Record's `observed` value is evidence about the
        # build, not the fact the catalog serves.
        "association_coverage": bundle.association_coverage,
        "n_analyses": observed.get("n_analyses"),
        "n_variants": observed.get("n_variants"),
        "n_associations": observed.get("n_associations"),
        "store_bytes": observed.get("store_bytes"),
        **_store_facts(observed),
        "format_version": observed.get("format_version"),
        "opengwasdb_version": environment.get("opengwasdb_version"),
        "source_snapshot_id": release.get("source_snapshot_id"),
        "accepted_at": release.get("accepted_at"),
        "validated_at": validation.get("validated_at"),
        "notes": release.get("notes"),
        "release_id": release_bundle.registered_release_id(bundle),
        "completion_panel": panel,
    }
    row = []
    for column, kind in STORE_COLUMNS.items():
        value = facts[column]
        if value is not None and kind.startswith("INTEGER"):
            if isinstance(value, bool) or not isinstance(value, int) or not INT64_MIN <= value <= INT64_MAX:
                raise RefusedRow(f"Validation Record: {column} {value!r} is not an integer SQLite can store")
            if column == "n_associations" and value < 0:
                raise RefusedRow(f"Validation Record: {column} {value!r} is not a non-negative integer")
        elif value is not None:
            value = str(value)
        row.append(value)
    return tuple(row)


@cache
def _continuous_sample_size_kinds() -> frozenset[str]:
    """Every sample size kind but `case_control` (#362).

    The vocabulary is opengwasdb's, imported rather than restated, so a kind it
    adds (or retires) changes this rule with no edit here. Imported lazily, as
    `_admit` does, so importing the catalog stays cheap.
    """
    from opengwasdb.model.enums import SampleSizeKind

    return frozenset(member.value for member in SampleSizeKind) - {"case_control"}


def outcome_type(stored_effect_scale: str | None, sample_size_kind: str | None) -> str | None:
    """`binary`, `continuous` or None.

    Binary when `sample_size_kind` is `case_control` or `stored_effect_scale` is
    `log_or` (#324): an `sd` effect with case counts is a binary trait stored in
    SD units. Continuous for `sd` with any other sample size kind: a `total`
    sample size or a `variant_level` one, because standardised units do not
    depend on the sample size's granularity (#362). None for every other pair,
    including a blank, rather than a guess: `source_units` too, which may be a
    yes/no trait analysed as 0/1 (ADR 0047).
    """
    if sample_size_kind == "case_control" or stored_effect_scale == "log_or":
        return "binary"
    if stored_effect_scale == "sd" and sample_size_kind in _continuous_sample_size_kinds():
        return "continuous"
    return None


def ancestry_category(assigned_ancestry: str | None, source_ancestry_label: str | None) -> str | None:
    """The catalog's ancestry dimension: Assigned Ancestry when set, `META` when it is
    empty and the Source Ancestry Label is exactly `META`, None (unassigned) otherwise."""
    if assigned_ancestry is not None:
        return assigned_ancestry
    return "META" if source_ancestry_label == "META" else None


def trait_class(context: str | None, tissue: str | None, trait_chr: str | None) -> str:
    """`molecular` when any of the three is set, `phenotype` otherwise."""
    return "molecular" if any(value is not None for value in (context, tissue, trait_chr)) else "phenotype"


def effect_scale_notes(bundle: release_bundle.Bundle) -> dict[str, str]:
    """What each Analysis's stored scale means, by id, where the Validation Record's effect-scale
    corrections say more than its code: the latest correction of an Analysis that divided it by the SD
    its own SEs imply (`divide_sd`) makes it `bundle.DIVIDE_SD_WORDS`, never the trait's
    own SD (#643). An Analysis read from a copy that `z_to_beta` repaired is
    `bundle.Z_TO_BETA_WORDS`, from the bundle's record of its repaired copies, which holds the rows as
    they stand. Read from those records, never from the cells, which a Store with a source SD of the
    same method would share."""
    repairs = bundle.root / release_bundle.SOURCE_REPAIRS_SIDECAR
    notes = (dict.fromkeys(release_bundle.z_to_beta_ids(*release_bundle.read_sidecar_rows(repairs)),
                           release_bundle.Z_TO_BETA_WORDS) if repairs.is_file() else {})
    entries = _mapping(bundle.validation).get(release_bundle.EFFECT_SCALE_HISTORY)
    if entries is None:
        return notes
    if not isinstance(entries, list) or not all(isinstance(e, Mapping) for e in entries):
        raise RefusedRow(f"validation.yaml's {release_bundle.EFFECT_SCALE_HISTORY} is not a list of corrections")
    latest: dict[str, str] = {}
    for entry in entries:
        for item in entry.get("rescaled") or []:
            if not (isinstance(item, Mapping) and isinstance(item.get("analysis_id"), str)
                    and isinstance(item.get("basis"), str)):
                raise RefusedRow(f"validation.yaml's {release_bundle.EFFECT_SCALE_HISTORY} holds a rescaled Analysis "
                                 f"without an analysis_id and basis: {item!r:.120}")
            # Neither moves the scale: one corrects a recorded N, the other says what the effect is.
            if item["basis"] not in ("sample_size_only", "labels_only"):
                latest[item["analysis_id"]] = item["basis"]
    return {**{aid: release_bundle.DIVIDE_SD_WORDS for aid, basis in latest.items() if basis == "divide_sd"},
            **notes}


def _analysis_row(
    bundle: release_bundle.Bundle,
    row: Mapping[str, str],
    listed: bool,
    store_measurements: Mapping[str, Any],
    notes: Mapping[str, str],
    tables: licences.Tables,
    descriptions: reviewed.Descriptions,
    years: dated.Years,
    shares: Mapping[str, estimated.Shares],
) -> tuple:
    analysis_id = (row.get("analysis_id") or "").strip()
    values = {
        column: _typed(analysis_id, column, kind, row.get(column))
        for column, kind in MANIFEST_COLUMNS.items()
    }
    values.update({column: store_measurements.get(column) for column in STORE_ANALYSIS_COLUMNS})
    # The built release decides these; its table overrides the manifest when it has the column (#618).
    values.update({column: store_measurements[column] for column in PHYSICAL_MANIFEST_COLUMNS
                   if column in store_measurements})
    from_source = values["analysis_label"] is None and values["source_label"] is not None
    if from_source:
        values["analysis_label"] = values["source_label"]
    label, label_source = descriptions.label(bundle.store_id, analysis_id, values["analysis_label"])
    mixture = descriptions.ancestry.get((bundle.store_id, analysis_id))
    year, year_kind = years.year(bundle.store_id, analysis_id, values["publication_pmid"])
    values.update(
        id=f"{bundle.store_id}:{analysis_id}",
        store_id=bundle.store_id,
        analysis_id=analysis_id,
        status=bundle.status,
        listed=int(listed),
        analysis_label=label,
        label_source=label_source,
        # A reviewed label is curated, whatever it replaces.
        label_from_source=int(from_source and label_source != reviewed.FROM_TABLE),
        ancestry_groups=mixture.groups if mixture else None,
        assigned_ancestry_share=mixture.share if mixture else None,
        outcome_type=outcome_type(values["stored_effect_scale"], values["sample_size_kind"]),
        ancestry_category=ancestry_category(values["assigned_ancestry"], values["source_ancestry_label"]),
        trait_class=trait_class(values["context"], values["tissue"], values["trait_chr"]),
        effect_scale_note=notes.get(analysis_id),
        year=year,
        year_kind=year_kind,
        # Filled in from the Store's silhouettes file, when there is one (`database._write_silhouettes`).
        n_observed=None,
    )
    values.update(zip(estimated.COLUMNS, shares.get(analysis_id) or (None,) * len(estimated.COLUMNS)))
    # The study is the source's id, which the tables are keyed by; a row without one is its own.
    shown = tables.resolve(values["license"], values["source_analysis_id"] or analysis_id)
    values.update(license=shown.license, license_commercial_use=shown.commercial_use, license_source=shown.source)
    return tuple(values[column] for column in ANALYSIS_COLUMNS)


#: No licence tables: every row's licence is its own cell, with no commercial use.
NO_LICENCE_TABLES = licences.Tables({}, {}, {}, ())


def _text(row: Mapping[str, str], column: str) -> str | None:
    """A text cell as the catalog holds it: stripped, None when empty or absent."""
    return (row.get(column) or "").strip() or None


def _typed(
    analysis_id: str, column: str, kind: str, cell: str | None, *, source: str = "analyses.tsv"
) -> Any:
    """A table cell as its column's type; empty or absent is NULL, never 0 or ''."""
    if cell is None or not cell.strip():
        return None
    text = cell.strip()
    if kind == "TEXT":
        return text
    if text == "NaN" and column in NAN_IS_ABSENT:
        return None
    where = f"{source} row {analysis_id!r}: {column} {text!r}"
    try:
        number = Decimal(text)
    except InvalidOperation:
        number = None
    # Finiteness first: comparing or converting a NaN, sNaN or infinity raises.
    if kind == "INTEGER":
        if number is None or not number.is_finite() or number != number.to_integral_value():
            raise RefusedRow(f"{where} is not an integer")
        value = int(number)
        if not INT64_MIN <= value <= INT64_MAX:
            raise RefusedRow(f"{where} is not an integer SQLite can store")
        return value
    if number is None or not number.is_finite():
        raise RefusedRow(f"{where} is not a finite number")
    value = float(number)
    # A finite, nonzero value must not become 0.0 or inf: that is a wrong value, not a rounded one.
    if not isfinite(value) or (value == 0.0 and number != 0):
        raise RefusedRow(f"{where} is not representable as a REAL")
    return value
