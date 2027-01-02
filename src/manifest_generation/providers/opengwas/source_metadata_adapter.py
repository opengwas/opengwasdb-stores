"""The legacy OpenGWAS collection's Source Metadata Table (#647, ADR 0046).

Reads the checked snapshot (``legacy_inputs.load_snapshot``) and writes one canonical row per
legacy study the splice list takes (``set`` ``ieu`` or ``bbj``, ``status`` ``in``). The splice list is the
intent; the study facts come from three of the data session's tables, in this order:

1. ``ieu-ab-legacy-metadata.tsv``: the legacy site's own JSON for each study (``json`` ``yes``);
2. ``ieu-ab-triage.tsv``: the legacy public catalogue's entry, for a study with no JSON;
3. ``ieu-b-papers.tsv``: a PubMed ID the data session found for an ``ieu-b`` study that records
   none, taken only when its ``confidence`` is ``sure`` or ``likely`` (``check`` and ``none
   found`` stay missing, and are listed).

| Legacy field | Canonical column |
|---|---|
| ``id`` | ``source_analysis_id``; the Store keeps it (``analysis_id`` blank, ADR 0046 §4) |
| splice list ``trait`` | ``source_trait_label`` (the data session's, e.g. the iCOGS relabels) |
| ``ontology`` | ``source_trait_ontology_id``: ``;`` or ``,`` lists joined by ``, ``, ``EFO_0004465`` written ``EFO:0004465`` |
| ``population`` | ``source_ancestry_label``, and its tracked-map translation as ``source_superpopulation`` |
| ``ncase``, ``ncontrol`` | ``study_design`` ``case-control`` when both are positive or the scale is log odds, with the positive counts; else ``quantitative`` with none |
| ``sample_size`` | ``sample_size``; else the two counts' sum |
| splice list, then legacy ``unit`` | ``declared_effect_scale``: ``log_or`` for log odds, ``sd`` for SD units; else the screen's ``declared_scale`` |
| the same ``unit`` | ``original_effect_scale``, the unit of the source's effects (``original_unit``): ``log_or``, ``sd`` (``SD (cm)`` too), ``mmHg``, or the unit as given; ``not stated``, and listed, where it is missing or unreadable |
| ``pmid``, ``doi``, ``author``, ``consortium`` | ``publication_pmid`` (``0`` is none; else ``ieu-b-papers.tsv``'s, then the reviewed ``pmids.tsv``'s, of ``sure`` or ``likely`` confidence), ``publication_doi`` (percent-decoded), ``first_author``, ``consortium`` |

The study design follows the scale the data session's effect-scale screen tested, so the scale
a study is screened on is the scale its method tier stores: a log-odds study with no counts is
``case-control`` without them, listed under ``case_control_counts``, and OGS-00011's policy
excludes it until a reviewed row gives them. Missing values stay missing:
``NA``, ``\\N``, ``0`` for a PubMed ID and a blank cell are all "the source gives none", never a
default. Year, sex and unit have no canonical column; they are written beside the table in
``<table stem>.facts.tsv``, and every field's coverage and every study missing it in
``<table stem>.provenance.yaml``. Collection-wide facts -- GRCh38 (every file was lifted),
the terms, MRC-IEU's OpenGWAS -- are the release config's defaults.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import unquote

import yaml

from manifest_generation import REPO_ROOT
from manifest_generation.connector_tsv import write_connector
from manifest_generation.providers.opengwas.legacy_inputs import LEGACY_SETS, Snapshot, repository_path, sha256_file
from manifest_generation.source_ancestry import (
    SourceLabelTranslation,
    UnknownSourceAncestryLabel,
    load_source_label_translation,
)
from manifest_generation.source_metadata_table import SOURCE_METADATA_TABLE, load_source_metadata_table
from ogstores import record_files

#: Values the legacy tables use for "none".
MISSING = frozenset({"", "NA", "\\N", "\\\\N", "nan", "NaN", "None"})
#: The columns this adapter writes.
COLUMNS: tuple[str, ...] = (
    "source_analysis_id", "source_trait_label", "source_trait_ontology_id", "source_ancestry_label",
    "source_superpopulation", "study_design", "declared_effect_scale", "original_effect_scale", "sample_size", "n_cases",
    "n_controls", "publication_pmid", "publication_doi", "first_author", "consortium",
)
FACT_COLUMNS: tuple[str, ...] = ("analysis_id", "publication_year", "sex", "unit", "unit_from")
#: The fields whose absence is listed, by name: the canonical ones and the three facts. A unit the
#: source gives but :func:`original_unit` cannot read is listed under ``original_effect_scale``.
LISTED_FIELDS: tuple[str, ...] = (
    "source_trait_label", "source_trait_ontology_id", "source_ancestry_label", "source_superpopulation",
    "sample_size", "publication_pmid", "first_author", "consortium", "publication_year", "sex", "unit",
    "original_effect_scale",
)
#: ``ieu-b-papers.tsv`` confidences that are taken as the study's PubMed ID.
PAPER_CONFIDENCES = ("sure", "likely")
#: The data session's reviewed PubMed IDs (``reviewed-rows/legacy/pmids.tsv``, a snapshot input):
#: its exact columns. A row fills a PubMed ID still missing after the legacy JSON, the catalogue
#: and ``ieu-b-papers.tsv``, when its confidence is one of :data:`PAPER_CONFIDENCES`.
REVIEWED_PMID_COLUMNS = ("analysis_id", "pmid", "confidence", "basis")
#: ``original_effect_scale`` for a study whose source gives no unit, or one that cannot be read:
#: what is known, and no scale. Its stored scale is the engine's estimate or a reviewed row's.
NOT_STATED = "not stated"
_LOG_ODDS = re.compile(r"\A(log ?odds( ratio)?|logor|log\(or\)|log or)\Z", re.IGNORECASE)
_SD = re.compile(r"\A(sd|standard deviations?)( \(.*\))?\Z", re.IGNORECASE)
_COUNT = re.compile(r"\A[0-9]+(\.0+)?\Z")
_UNDERSCORE_CURIE = re.compile(r"\A([A-Za-z]+)_([0-9A-Za-z]+)\Z")


def present(value: str | None) -> str:
    """`value`, or blank when it is one of the legacy spellings of "none"."""
    value = (value or "").strip()
    return "" if value in MISSING else value


def _count(value: str) -> str:
    value = present(value)
    if not value:
        return ""
    if not _COUNT.match(value):
        raise ValueError(f"{value!r} is not a count")
    return str(int(float(value)))


def declared_scale(unit: str) -> str:
    """The Stored Effect Scale a legacy unit names, or blank when it names none plainly."""
    unit = present(unit)
    if _LOG_ODDS.match(unit):
        return "log_or"
    if _SD.match(unit):
        return "sd"
    return ""


#: Units that state no scale at all: an arbitrary score, a tool's name, a bare "ratio" (of what?).
#: A unit that names what the effect is per, however unusual ("standardised rank-transformed
#: difference score"), is the source's, and is kept as written.
_UNREADABLE_UNIT = re.compile(r"arbitrary|beta_bolt|\Aratio\Z", re.IGNORECASE)
_MM_HG = re.compile(r"\Amm ?hg\Z", re.IGNORECASE)


def original_unit(unit: str) -> str:
    """The unit of a study's effects as the source states it, for ``original_effect_scale``.

    ``log_or`` and ``sd`` where it names log odds or standard deviations (``SD (cm)``: per SD,
    measured in cm), ``mmHg`` for either spelling, the unit as given otherwise, and blank where
    the source gives none or one that cannot be read (:data:`_UNREADABLE_UNIT`) -- never a default.
    That blank is written as :data:`NOT_STATED`.
    """
    unit = present(unit)
    if not unit or _UNREADABLE_UNIT.search(unit):
        return ""
    if declared_scale(unit) == "log_or" or unit.lower() in ("logor", "log(or)"):
        return "log_or"
    lowered = unit.lower()
    if (declared_scale(unit) == "sd" or lowered.startswith("sd (") or lowered.startswith("1 sd =")
            or lowered.startswith("standard deviation")):
        return "sd"
    if _MM_HG.match(unit):
        return "mmHg"
    return unit


def _reviewed_pmids(rows: list[dict[str, str]], splice_ids: set[str], problems: list[str]) -> dict[str, dict[str, str]]:
    """``pmids.tsv``'s usable rows by Analysis; a malformed row is a problem, never skipped."""
    found: dict[str, dict[str, str]] = {}
    for row in rows:
        analysis_id, pmid = row.get("analysis_id", ""), present(row.get("pmid"))
        if set(REVIEWED_PMID_COLUMNS) - set(row):
            problems.append(f"pmids.tsv has columns {sorted(row)}, not {list(REVIEWED_PMID_COLUMNS)}")
            break
        if analysis_id in found:
            problems.append(f"pmids.tsv: {analysis_id} is listed twice")
        elif analysis_id not in splice_ids:
            problems.append(f"pmids.tsv: {analysis_id} is not on the splice list")
        elif not re.fullmatch(r"[1-9][0-9]*", pmid):
            problems.append(f"pmids.tsv: {analysis_id}: PubMed ID {pmid!r} is not a positive integer")
        elif row["confidence"] in PAPER_CONFIDENCES:
            found[analysis_id] = row
        else:
            found.setdefault(analysis_id, {})
    return {k: v for k, v in found.items() if v}


def ontology_terms(value: str) -> str:
    """The legacy ``ontology`` cell as the contract's list: split on ``,`` or ``;``, joined by ``, ``,
    with ``EFO_0004465``-style terms written as CURIEs and every other term as given."""
    terms = [term.strip() for term in re.split(r"[,;]", present(value)) if term.strip()]
    return ", ".join(_UNDERSCORE_CURIE.sub(r"\1:\2", term) for term in terms)


@dataclass
class LegacyMetadata:
    """What the adapter derived: the table's rows, the facts beside it, and what is missing."""

    rows: list[dict[str, str]]
    facts: list[dict[str, str]]
    missing: dict[str, list[str]] = field(default_factory=dict)
    from_papers: dict[str, str] = field(default_factory=dict)
    from_reviewed_pmids: dict[str, str] = field(default_factory=dict)
    from_catalogue: list[str] = field(default_factory=list)


def legacy_metadata(snapshot: Snapshot, translation: SourceLabelTranslation) -> LegacyMetadata:
    """One canonical row per study the splice list takes, in splice-list order."""
    splice = [row for row in snapshot.tables["splice-list.tsv"] if row["set"] in LEGACY_SETS and row["status"] == "in"]
    legacy = {row["id"]: row for row in snapshot.tables["ieu-ab-legacy-metadata.tsv"]}
    catalogue = {row["id"]: row for row in snapshot.tables["ieu-ab-triage.tsv"]}
    papers = {row["id"]: row for row in snapshot.tables["ieu-b-papers.tsv"]}
    screened = {row["analysis_id"]: row for row in snapshot.tables.get("effect-scale-screen.tsv", [])}
    problems: list[str] = []
    reviewed_pmids = _reviewed_pmids(snapshot.tables.get("pmids.tsv", []),
                                     {row["analysis_id"] for row in splice}, problems)
    result = LegacyMetadata(rows=[], facts=[])
    for planned in splice:
        analysis_id = planned["analysis_id"]
        own = legacy.get(analysis_id, {})
        listed = catalogue.get(analysis_id, {})
        if not own and not listed:
            problems.append(f"{analysis_id}: neither the legacy metadata nor the catalogue lists it")
            continue
        if own.get("json") != "yes":
            result.from_catalogue.append(analysis_id)

        def fact(name: str, catalogue_name: str | None = None) -> str:
            return present(own.get(name)) or present(listed.get(catalogue_name or name))

        try:
            cases, controls = _count(own.get("ncase", "")), _count(own.get("ncontrol", ""))
            sample_size = _count(fact("sample_size"))
        except ValueError as exc:
            problems.append(f"{analysis_id}: {exc}")
            continue
        label = present(own.get("population")) or present(listed.get("population"))
        try:
            superpopulation = translation.superpopulation(label)
        except UnknownSourceAncestryLabel as exc:  # named, never left blank
            problems.append(f"{analysis_id}: {exc}")
            continue
        pmid = fact("pmid")
        if pmid == "0":
            pmid = ""
        paper = papers.get(analysis_id, {})
        if not pmid and present(paper.get("pmid")) and paper.get("confidence") in PAPER_CONFIDENCES:
            pmid = present(paper["pmid"])
            result.from_papers[analysis_id] = paper["confidence"]
        reviewed = reviewed_pmids.get(analysis_id, {})
        if pmid and reviewed and analysis_id in result.from_papers and reviewed["pmid"] != pmid:
            problems.append(f"{analysis_id}: pmids.tsv gives {reviewed['pmid']}, ieu-b-papers.tsv {pmid}")
            continue
        if not pmid and reviewed:
            pmid = reviewed["pmid"]
            result.from_reviewed_pmids[analysis_id] = reviewed["confidence"]
        if pmid and not re.fullmatch(r"[1-9][0-9]*", pmid):
            problems.append(f"{analysis_id}: PubMed ID {pmid!r} is not a positive integer")
            continue
        unit_from, unit = "splice-list.tsv", present(planned.get("unit"))
        if not unit:
            unit_from, unit = ("ieu-ab-legacy-metadata.tsv", present(own.get("unit")))
        if not unit:
            unit_from, unit = ("ieu-ab-triage.tsv", present(listed.get("unit")))
        # The scale the unit names, else the one the data session screened it on; a study on
        # log odds is case-control, with whatever counts the source gives.
        scale = declared_scale(unit) or (screened.get(analysis_id, {}).get("declared_scale", "")
                                         if screened.get(analysis_id, {}).get("declared_scale") in ("log_or", "sd") else "")
        both_counts = bool(cases and controls and int(cases) > 0 and int(controls) > 0)
        case_control = both_counts or scale == "log_or"
        if both_counts and not sample_size:
            sample_size = str(int(cases) + int(controls))
        if case_control and not both_counts:
            result.missing.setdefault("case_control_counts", []).append(analysis_id)
        row = {
            "source_analysis_id": analysis_id,
            "source_trait_label": present(planned.get("trait")) or fact("trait"),
            "source_trait_ontology_id": ontology_terms(own.get("ontology", "")),
            "source_ancestry_label": label,
            "source_superpopulation": superpopulation,
            "study_design": "case-control" if case_control else "quantitative",
            "declared_effect_scale": scale,
            "original_effect_scale": original_unit(unit) or NOT_STATED,
            "sample_size": sample_size,
            "n_cases": cases if case_control and cases and int(cases) > 0 else "",
            "n_controls": controls if case_control and controls and int(controls) > 0 else "",
            "publication_pmid": pmid,
            "publication_doi": unquote(present(own.get("doi"))),
            "first_author": fact("author"),
            "consortium": fact("consortium"),
        }
        facts = {
            "analysis_id": analysis_id, "publication_year": fact("year"), "sex": fact("sex"),
            "unit": unit, "unit_from": unit_from if unit else "",
        }
        result.rows.append(row)
        result.facts.append(facts)
        for name in LISTED_FIELDS:
            if not (row.get(name) or facts.get(name)) or (name == "original_effect_scale" and row[name] == NOT_STATED):
                result.missing.setdefault(name, []).append(analysis_id)
    if problems:
        raise ValueError("the legacy metadata cannot be written:\n  - " + "\n  - ".join(problems))
    return result


def write_source_metadata_table(
    snapshot: Snapshot, out: Path, *, repo_root: Path = REPO_ROOT,
) -> LegacyMetadata:
    """Write the table, its facts and provenance beside it, and load the table back as the gate."""
    out = Path(out)
    derived = legacy_metadata(snapshot, load_source_label_translation(repo_root))
    write_connector(out, SOURCE_METADATA_TABLE, COLUMNS, derived.rows)
    try:
        load_source_metadata_table(out)
    except Exception:
        record_files.stored(out).unlink()
        raise
    stem = out.name.removesuffix(".tsv")
    facts_path = out.with_name(f"{stem}.facts.tsv")
    facts_path.write_text(
        "\t".join(FACT_COLUMNS) + "\n"
        + "".join("\t".join(row[c] for c in FACT_COLUMNS) + "\n" for row in derived.facts),
        encoding="utf-8",
    )
    provenance: dict[str, Any] = {
        "written_by": "manifest_generation.providers.opengwas.source_metadata_adapter",
        "snapshot": {"directory": repository_path(snapshot.directory), "taken_on": snapshot.taken_on,
                     "record_sha256": snapshot.record_sha256},
        "table": {"path": out.name, "sha256": record_files.sha256(out), "rows": len(derived.rows)},
        "facts": {"path": facts_path.name, "sha256": sha256_file(facts_path)},
        "from_catalogue": {"why": "no legacy JSON: the public catalogue's entry is used",
                           "analyses": derived.from_catalogue},
        "pmid_from_papers": {"why": f"ieu-b-papers.tsv, confidence {' or '.join(PAPER_CONFIDENCES)}",
                             "analyses": dict(sorted(derived.from_papers.items()))},
        "pmid_from_reviewed": {"why": f"pmids.tsv, confidence {' or '.join(PAPER_CONFIDENCES)}, where nothing else gives one",
                               "analyses": dict(sorted(derived.from_reviewed_pmids.items()))},
        "missing": {name: {"count": len(ids), "analyses": ids} for name, ids in sorted(derived.missing.items())},
    }
    out.with_name(f"{stem}.provenance.yaml").write_text(yaml.safe_dump(provenance, sort_keys=False), encoding="utf-8")
    return derived


def present_counts(derived: LegacyMetadata) -> Mapping[str, int]:
    """How many studies lack each listed field."""
    return {name: len(ids) for name, ids in sorted(derived.missing.items())}
