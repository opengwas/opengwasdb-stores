"""LD panels as rows of `ld-resources.tsv`: read from `resource.yaml` declarations (#540).

An LD panel is a Reference Resource, not a record: `resources/reference-resources/
<resource_id>/resource.yaml` with `kind: ld_panel` declares it, and the registry
lists it beside the LD Stores (docs/spec/ld-store-registry.md, ADR 0042). One
declaration gives one row per ancestry it declares, each with the id its
`ld_ids` map gives that ancestry. Nothing here opens a panel directory: the
counts are in the declaration, measured on the host by
`tools/ld-panel/measure_panel.py`, and a count the declaration does not hold is
`None`, an empty cell, never `0`.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ogstores.bundle import ACCESS_POSTURES
from ogstores.resources import (
    DECLARATION_FILENAME,
    REFERENCE_RESOURCES_DIR,
    ReferenceResourceError,
    load_resource_declaration,
)

from ld_registry.ids import is_valid_ld_id
from ld_registry.record import KINDS, lookup, sha256_error
from ld_registry.rows import Value, keyed, panel_representation

PANEL_KIND = "ld_panel"
#: The `provenance` column of a panel row: it is built from genotypes.
PANEL_PROVENANCE = "genotypes"


#: A CPRA-native panel's identity section (#576): its digest, its Byte Genome's, and its source Stores.
CPRA_PANEL = "cpra_panel"
#: Each `cpra_panel.sources` entry: the source Store's record, kind, panel id and engine digest (ADR 0106 §4).
SOURCE_FIELDS = ("ld_id", "kind", "id", "digest")
#: A source that is a published LD release, read directly by the engine (opengwasdb ADR 0121): its kind, and the id
#: the panel's manifest gives that ancestry's release. It is no Store and has no record, so its entry names its URL.
RELEASE_IDS = {"panukb_matrix": "UKBB.{group}.ldadj"}
#: Pan-UKB's name for an ancestry's group, where it is not the ancestry's own (opengwasdb ADR 0121).
RELEASE_GROUPS = {"SAS": "CSA"}
RELEASE_FIELDS = ("kind", "id", "digest", "url")
#: Why a panel declaration has no rows (#576): a panel the registry no longer lists says so, and why, in place
#: of its `ld_ids`. A declaration with neither is refused, so a forgotten id is never a missing row.
UNLISTED = "unlisted"


class PanelError(ValueError):
    """A panel declaration the registry cannot list."""


def _ancestries(where: Path, document: Mapping[str, Any]) -> list[str]:
    declared = document.get("ancestry")
    ancestries = [declared] if isinstance(declared, str) else list(declared or [])
    if not ancestries:
        raise PanelError(f"{where}: ancestry is required: an ld_panel declares at least one")
    return ancestries


def _location(document: Mapping[str, Any], ancestry: str, several: bool) -> str | None:
    location = document.get("location")
    if location is None:
        return None
    if several:
        return f"{location}/{ancestry}"
    if document.get("ancestry_dir"):
        alias = f" (-> {document['physical_directory']})" if document.get("physical_directory") else ""
        return f"{location}/{document['ancestry_dir']}{alias}"
    return str(location)


def _check_keys(where: Path, field: str, mapping: Mapping[str, Any], ancestries: list[str]) -> None:
    """A per-ancestry mapping names every declared ancestry and no other: a misspelling is an error, not an empty cell."""
    missing = [a for a in ancestries if a not in mapping]
    extra = [str(a) for a in mapping if a not in ancestries]
    if missing or extra:
        problems = ([f"has no entry for ancestry {', '.join(missing)}"] if missing else []) + (
            [f"names {', '.join(extra)}, which the panel does not declare"] if extra else []
        )
        raise PanelError(f"{where}: {field} {' and '.join(problems)}")


def _check_release(where: Path, name: str, entry: Mapping[str, Any], ancestry: str) -> None:
    """A published release's entry: its fields, its https URL, and the panel's own ancestry's release."""
    if set(entry) != set(RELEASE_FIELDS):
        raise PanelError(f"{where}: {name} is a published release ({entry['kind']}): it holds exactly "
                         f"{', '.join(RELEASE_FIELDS)}")
    expected = RELEASE_IDS[entry["kind"]].format(group=RELEASE_GROUPS.get(ancestry, ancestry))
    if entry["id"] != expected:
        raise PanelError(f"{where}: {name}.id: {entry['id']!r} is not the {ancestry} release, {expected!r}")
    if not isinstance(entry["url"], str) or not entry["url"].startswith("https://"):
        raise PanelError(f"{where}: {name}.url: {entry['url']!r} is not an https URL")


def _check_store(where: Path, name: str, entry: Mapping[str, Any]) -> None:
    """A source Store's entry, for shape: `lineage_errors` holds it to its record."""
    if set(entry) != set(SOURCE_FIELDS):
        raise PanelError(f"{where}: {name} holds exactly {', '.join(SOURCE_FIELDS)}")
    if not is_valid_ld_id(entry["ld_id"]):
        raise PanelError(f"{where}: {name}.ld_id: {entry['ld_id']!r} does not match 'OGL-\\d{{5}}' (ADR 0042)")
    if entry["kind"] not in KINDS:
        raise PanelError(f"{where}: {name}.kind: {entry['kind']!r} is not one of {', '.join((*KINDS, *RELEASE_IDS))}")
    if not isinstance(entry["id"], str) or not entry["id"].strip():
        raise PanelError(f"{where}: {name}.id must be the source Store's panel id")


def _cpra_panel(where: Path, document: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The declaration's `cpra_panel` section, checked for shape; None when it declares none (an older panel).

    A CPRA-native panel (`opengwasdb ld panel`, #428, #539) is one ancestry's: its digest is
    `opengwasdb ld-panel-digest`'s of that ancestry's directory. Its sources are named by their records, or are
    published releases, which have none."""
    section = document.get(CPRA_PANEL)
    if section is None:
        return None
    if not isinstance(section, Mapping):
        raise PanelError(f"{where}: {CPRA_PANEL} must be a mapping, got {type(section).__name__}")
    ancestries = _ancestries(where, document)
    if len(ancestries) != 1:
        raise PanelError(f"{where}: a {CPRA_PANEL} declares one ancestry: its digest is one ancestry's panel")
    for field in ("digest", "sequence_digest"):
        problem = sha256_error(section.get(field))
        if problem:
            raise PanelError(f"{where}: {CPRA_PANEL}.{field}: {problem}")
    sources = section.get("sources")
    if not isinstance(sources, list) or not sources:
        raise PanelError(f"{where}: {CPRA_PANEL}.sources must list the panel's sources, each a Store's "
                         f"{', '.join(SOURCE_FIELDS)} or a published release's {', '.join(RELEASE_FIELDS)}")
    for number, entry in enumerate(sources):
        name = f"{CPRA_PANEL}.sources[{number}]"
        if not isinstance(entry, Mapping):
            raise PanelError(f"{where}: {name} must be a mapping, got {type(entry).__name__}")
        if entry.get("kind") in tuple(RELEASE_IDS):
            _check_release(where, name, entry, ancestries[0])
        else:
            _check_store(where, name, entry)
        problem = sha256_error(entry["digest"])
        if problem:
            raise PanelError(f"{where}: {name}.digest: {problem}")
    return section


def _listed(where: Path, document: Mapping[str, Any]) -> bool:
    """Whether the registry lists the declaration: it gives `ld_ids`, or `unlisted` and why, never both or neither."""
    reason = document.get(UNLISTED)
    if reason is None:
        return True
    if not isinstance(reason, str) or not reason.strip():
        raise PanelError(f"{where}: {UNLISTED} must say why the registry does not list the panel")
    if "ld_ids" in document:
        raise PanelError(f"{where}: declares both ld_ids and {UNLISTED}: a listed panel has ids, an unlisted one none")
    return False


def _rows(where: Path, document: Mapping[str, Any]) -> list[dict[str, Value]]:
    if not _listed(where, document):
        return []
    for field in ("resource_id", "used_for", "licence"):
        if not document.get(field):
            raise PanelError(f"{where}: {field} is required for an ld_panel")
    if document.get("access_posture") not in ACCESS_POSTURES:
        raise PanelError(f"{where}: access_posture {document.get('access_posture')!r} is not one of "
                         f"{', '.join(ACCESS_POSTURES)}")
    _cpra_panel(where, document)
    ancestries = _ancestries(where, document)
    several = len(ancestries) > 1
    ld = document.get("ld") or {}
    source = document.get("source") or {}
    ids = document.get("ld_ids") or {}
    _check_keys(where, "ld_ids", ids, ancestries)
    for ancestry in ancestries:
        if not is_valid_ld_id(ids[ancestry]):
            raise PanelError(f"{where}: ld_ids {ancestry}: {ids[ancestry]!r} does not match 'OGL-\\d{{5}}' (ADR 0042)")

    def declared(section: Mapping[str, Any], field: str) -> Mapping[str, Any]:
        """A declared count as a mapping from ancestry to value; an absent one is empty, so each cell is None."""
        value = section.get(field)
        name = f"{'ld' if section is ld else 'source'}.{field}"
        if value is None:
            return {}
        if isinstance(value, Mapping):
            _check_keys(where, name, value, ancestries)
            counts = value
        elif several:
            raise PanelError(f"{where}: {name} is one value for {len(ancestries)} ancestries; declare it per ancestry")
        else:
            counts = {ancestries[0]: value}
        for ancestry, count in counts.items():
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise PanelError(f"{where}: {name} {ancestry}: {count!r} is not a whole number")
        return counts

    n_individuals = declared(source, "n_individuals")
    n_variants, n_blocks, size = declared(ld, "n_variants"), declared(ld, "n_blocks"), declared(ld, "bytes")
    resource_id = document["resource_id"]
    return [
        keyed(
            {
                "ld_id": ids[ancestry],
                "label": f"{resource_id} ({ancestry})" if several else resource_id,
                "kind": PANEL_KIND,
                "provenance": PANEL_PROVENANCE,
                "status": document.get("status"),
                "used_for": document.get("used_for"),
                "ancestry": ancestry,
                "source_panel": source.get("cohort"),
                "n": n_individuals.get(ancestry),
                "reference_assembly": document.get("genome_build"),
                "representation": panel_representation(ld),
                "n_variants": n_variants.get(ancestry),
                "n_blocks": n_blocks.get(ancestry),
                "store_bytes": size.get(ancestry),
                "source": source.get("cohort"),
                "licence": document.get("licence"),
                "location": _location(document, ancestry, several),
                "record": (REFERENCE_RESOURCES_DIR / resource_id / DECLARATION_FILENAME).as_posix(),
                "notes": document.get("index_notes"),
                "access_posture": document["access_posture"],
            }
        )
        for ancestry in ancestries
    ]


def _require_resources_root(directory: Path) -> None:
    if directory.parts[-2:] != REFERENCE_RESOURCES_DIR.parts:
        raise PanelError(f"{directory}: is not a '{REFERENCE_RESOURCES_DIR.as_posix()}' directory")


def _declarations(directory: Path) -> list[tuple[Path, dict[str, Any]]]:
    """Each `ld_panel` declaration under `directory`, a `resources/reference-resources` directory, and its
    document: each file parsed once, by `ogstores.resources.load_resource_declaration`."""
    if not directory.is_dir():
        return []
    _require_resources_root(directory)
    found = []
    for entry in sorted(directory.iterdir()):
        where = entry / DECLARATION_FILENAME
        if not where.is_file():
            continue
        try:
            document = load_resource_declaration(entry.name, directory.parents[1])
        except ReferenceResourceError as exc:
            raise PanelError(str(exc)) from exc
        except (OSError, UnicodeError) as exc:
            raise PanelError(f"{where}: could not be read: {exc}") from exc
        if document.get("kind") == PANEL_KIND:
            found.append((where, document))
    return found


def declaration_files(resources_root: Path | str) -> list[Path]:
    """The `resource.yaml` of every `ld_panel` under `resources_root`, in directory order.

    The one place that says which declarations are panels: `panel_rows` reads them, and the Analysis
    Catalog's version hashes them (#537).
    """
    return [where for where, _ in _declarations(Path(resources_root))]


def panel_rows(resources_root: Path | str) -> list[dict[str, Value]]:
    """Every `ld_panel` declaration's rows under `resources_root` (`<repo>/resources/reference-resources`), in id order.

    A declaration the registry cannot list is refused, naming its file.
    """
    directory = Path(resources_root)
    _require_resources_root(directory)
    found: list[dict[str, Value]] = []
    where_by_id: dict[str, Path] = {}
    for where, document in _declarations(directory):
        for row in _rows(where, document):
            ld_id = str(row["ld_id"])
            if ld_id in where_by_id:
                raise PanelError(f"{where}: {ld_id} is also {where_by_id[ld_id]}'s; ids are assigned once")
            where_by_id[ld_id] = where
            found.append(row)
    return sorted(found, key=lambda row: str(row["ld_id"]))


def lineage_errors(resources_root: Path | str, records: list[Mapping[str, Any]]) -> list[str]:
    """Every way a CPRA-native panel's declared sources disagree with the records (#576), each naming the file.

    Each source must be a record of the kind, panel id, ancestry and engine digest (`engine_provenance_sha256`,
    ADR 0106 §4: the digest the panel's own manifest names it by) the declaration gives, on the panel's Byte
    Genome. A source named by the registry's `provenance_sha256` is another digest, and is refused. A published
    release has no record to hold it to: its digest is the one the panel's manifest records."""
    directory = Path(resources_root)
    _require_resources_root(directory)
    by_id = {str(r.get("ld_id")): r for r in records}
    problems: list[str] = []
    for where, document in _declarations(directory):
        section = _cpra_panel(where, document)
        if section is None:
            continue
        (ancestry,) = _ancestries(where, document)
        for number, source in enumerate(section["sources"]):
            if source["kind"] in RELEASE_IDS:
                continue
            name = f"{where}: {CPRA_PANEL}.sources[{number}] ({source['ld_id']})"
            found = by_id.get(source["ld_id"])
            if found is None:
                problems.append(f"{name} names no valid record under stores/ld")
                continue
            recorded = {
                "kind": found.get("kind"),
                "id": lookup(found, "provenance.source_panel")[1],
                "digest": found.get("engine_provenance_sha256"),
            }
            problems += [f"{name}.{field}: {source[field]!r}, but the record holds {value!r}"
                         for field, value in recorded.items() if source[field] != value]
            held = lookup(found, "provenance.ancestry")[1]
            if held != ancestry:
                problems.append(f"{name}: the record's ancestry is {held!r}, the panel's {ancestry!r}")
            genome = lookup(found, "provenance.cpra_normal_form.sequence.digest")[1]
            if genome != section["sequence_digest"]:
                problems.append(f"{name}: the record's Byte Genome is {genome!r}, but the panel's "
                                f"{CPRA_PANEL}.sequence_digest is {section['sequence_digest']!r}: a panel and its "
                                "sources share one genome")
    return problems
