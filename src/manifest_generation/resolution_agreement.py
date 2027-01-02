"""Whether the rows an Increment adds were resolved as its Store's were: one check every route passes.

ADR 0045 §1 (as amended by the owner on 27 December 2026) and ADR 0046 §1, §2 and §6. An
Increment's rows enter a Store only when every Resolution Receipt behind them agrees with
the receipt behind the Store:

- **settings**, exactly: the resolver settings and the content of every file they name,
  read back from each receipt's own argv and contract, and checked against the digest the
  receipt stored by its own formula, so neither a path nor a config is trusted;
- **admission policy**: the contract's floors, gates, Quality Checks and references
  (:data:`PINNED_CONTRACT_KEYS`), and for a shared Hybrid the whole shared policy
  (``shared_policy_digest``), which the bundle pins either in its receipt or, for a Store
  declared shared after it was made, in ``release.yaml``'s ``shared_hybrid.policy_digest``;
- **Source Collection**: a Store that is not a shared Hybrid takes rows from its own
  collection only, named by the Resolution Area its receipts were resolved in;
- **build**: the same engine build, or two builds a reviewed comparison in
  ``docs/data/reviewed-resolvers.json`` names as agreeing, which the Increment declares as
  ``resolver.build_review``. That review may also move the resolver's variant list
  (:func:`under_reviewed_reference`), the one setting that can.

Manifest Generation's rules (``generation_rules.check_with_contract``) call it on every
open Increment, so ``emit --increment`` (from generation or ``--from``) holds what it stages
to it and ``bundle-check`` holds a finished Increment to it. Generation also reads the
Store's receipt through it before it resolves. It reads receipts only, so it needs no
release config and no engine. It is Manifest Generation's, not the contract's: Store
Release Build reads nothing from a Resolution Area (ADR 0035, #284). A receipt is read only
when its bytes are the sha256 recorded for it; where the file at the recorded path has
changed or is gone, the copy kept by content in a Resolution Area's ``evidence/`` stands in
for it, looked for under the resolution root (:func:`resolution_areas`) by every route.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from manifest_generation import REPO_ROOT
from ogstores.engine import CONFIRMED, confirmation_problem

#: The reviewed comparisons that let a resolver build move (ADR 0045 §1, owner 27 Dec 2026).
REVIEWED_RESOLVERS: Path = REPO_ROOT / "docs" / "data" / "reviewed-resolvers.json"
REVIEWED_RESOLVERS_SCHEMA: str = "ogstores-reviewed-resolvers-v1"
_REVIEW_KEYS = frozenset({"builds", "reviewed", "evidence", "not_covered", "recorded", CONFIRMED})
#: What a review may also state (owner's ruling needed, ADR 0045): the resolver's variant list moved too.
VARIANT_REFERENCE: str = "variant_reference"
_BUILD_KEYS = frozenset({"opengwasdb_version", "opengwasdb_resolver_sha256", "opengwasdb_commit"})

#: The receipt contract's settings that admit an Analysis, which every Increment keeps from
#: its bundle (ADR 0045 §1, ADR 0046 §2): files by checksum, never by path.
PINNED_CONTRACT_KEYS: tuple[str, ...] = (
    "source_reader_capability", "maf_floor", "gates", "maf_threshold",
    "maf_filter_exempt_genotyping_technologies", "quality_checks", "extraction_panel_sha256",
    "ancestry_reference_sha256", "ancestry_groups_sha256", "resolver_variant_reference_sha256",
    "af_references", "shared_policy_digest",
)
#: A pinned key whose absence is itself a policy: no ``maf_threshold`` is no MAF floor.
ABSENCE_IS_POLICY: frozenset[str] = frozenset({"maf_threshold"})

#: The run's own tokens in a resolver argv, which are not settings: ``<exe> resolve-analyses
#: <manifest> <records-dir>`` before them, and these after.
RESOLVER_SUBCOMMAND: str = "resolve-analyses"
_RUN_FLAGS_WITH_VALUE: frozenset[str] = frozenset({"--n-workers"})
_RUN_FLAGS: frozenset[str] = frozenset({"--resume"})
_FILE_FLAG_KEYS: Mapping[str, tuple[str, str]] = {
    "--ancestry-reference": ("ancestry_reference", "ancestry_reference_sha256"),
    "--ancestry-groups": ("ancestry_groups", "ancestry_groups_sha256"),
    "--extraction-panel": ("extraction_panel", "extraction_panel_sha256"),
    "--variant-reference": ("resolver_variant_reference", "resolver_variant_reference_sha256"),
}
SETTINGS_FORMULA: int = 2


class AgreementError(ValueError):
    """A receipt cannot be read, or read back, as the record of how its rows were resolved."""


# ---------------------------------------------------------------------------
# The settings digest, in both formulas
# ---------------------------------------------------------------------------


def settings_digest(
    settings: Sequence[str], file_sha256: Mapping[str, str], build: tuple[str, str | None] | None = None
) -> str:
    """The settings digest: formula 2 without ``build``, formula 1 (the checkpoint's) with it."""
    payload: dict[str, Any] = {"settings": list(settings), "file_sha256": dict(file_sha256)}
    if build is not None:
        payload |= {"opengwasdb_version": build[0], "opengwasdb_resolver_sha256": build[1]}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def receipt_build(receipt: Mapping[str, Any]) -> tuple[str, str | None] | None:
    """The resolver build a receipt's contract records: its version and resolver-module digest."""
    contract = receipt.get("contract")
    if not isinstance(contract, Mapping) or not isinstance(contract.get("opengwasdb_version"), str):
        return None
    return contract["opengwasdb_version"], contract.get("opengwasdb_resolver_sha256")


def receipt_settings(receipt: Mapping[str, Any]) -> list[str]:
    """The resolver settings a receipt's argv ran with: the argv less the run's own tokens."""
    argv = (receipt.get("resolver") or {}).get("argv")
    if not (isinstance(argv, list) and len(argv) >= 4 and argv[1] == RESOLVER_SUBCOMMAND
            and all(isinstance(token, str) for token in argv)):
        raise AgreementError(f"records no `{RESOLVER_SUBCOMMAND}` argv to read its settings from")
    settings, rest = [], iter(argv[4:])
    for token in rest:
        if token in _RUN_FLAGS_WITH_VALUE:
            next(rest, None)
        elif token not in _RUN_FLAGS:
            settings.append(token)
    return settings


def receipt_setting_files(receipt: Mapping[str, Any], settings: Sequence[str]) -> dict[str, str]:
    """The checksum of each file ``settings`` name, as the receipt's contract records them."""
    contract = receipt.get("contract") if isinstance(receipt.get("contract"), Mapping) else {}
    files: dict[str, str] = {}
    references = {r.get("location"): r.get("sha256") for r in contract.get("af_references") or []
                  if isinstance(r, Mapping)}

    def record(name: str, sha256: Any) -> None:
        if files.setdefault(name, str(sha256)) != str(sha256):
            raise AgreementError(f"names {name} twice, and its contract records two checksums for it")

    for flag, value in zip(settings[:-1], settings[1:]):
        if flag in _FILE_FLAG_KEYS:
            path_key, sha_key = _FILE_FLAG_KEYS[flag]
            if contract.get(path_key) != value or not contract.get(sha_key):
                raise AgreementError(f"names {value} ({flag}), whose checksum its contract does not record")
            record(value, contract[sha_key])
        elif flag == "--af-reference":
            path = value.partition("=")[2]
            if not references.get(path):
                raise AgreementError(f"names {path} (--af-reference), whose checksum its contract does not record")
            record(path, references[path])
        elif flag == "--chain-file":
            chain = contract.get("liftover_chain")
            if not (isinstance(chain, Mapping) and chain.get("location") == value and chain.get("sha256")):
                raise AgreementError(f"names {value} (--chain-file), whose checksum its contract does not record")
            record(value, chain["sha256"])
        elif flag == "--column-map":
            column_map = contract.get("column_map")
            if not (isinstance(column_map, Mapping) and column_map.get("sha256")):
                raise AgreementError(f"names {value} (--column-map), whose checksum its contract does not record")
            record(f"column-map:{value}", column_map["sha256"])
    return files


def read_back(receipt: Mapping[str, Any]) -> tuple[list[str], dict[str, str]]:
    """A receipt's settings and their files' checksums, shown to give the digest it stored.

    Formula 1 receipts are checked with the build their own contract records, so OGS-00011's
    ``79e2d2c3…`` reads back on any host, its install gone or not.
    """
    settings = receipt_settings(receipt)
    files = receipt_setting_files(receipt, settings)
    resolver = receipt.get("resolver") or {}
    formula = resolver.get("settings_formula", 1)
    if formula == SETTINGS_FORMULA:
        computed = settings_digest(settings, files)
    elif formula == 1:
        build = receipt_build(receipt)
        if build is None:
            raise AgreementError("is formula 1 and its contract records no build")
        computed = settings_digest(settings, files, build)
    else:
        raise AgreementError(f"has settings_formula {formula!r}, which this tool does not compute")
    if computed != resolver.get("settings_digest"):
        raise AgreementError(
            f"stores settings_digest {resolver.get('settings_digest')!r}, but its own argv and contract give "
            f"{computed} (formula {formula})"
        )
    return settings, files


# ---------------------------------------------------------------------------
# Reading a receipt by its recorded bytes
# ---------------------------------------------------------------------------


def read_receipt(path: str | Path | None, sha256: str | None, *, areas: Iterable[Path] = ()) -> dict[str, Any]:
    """The receipt recorded at ``path`` with ``sha256`` (:func:`locate_receipt`), parsed."""
    return locate_receipt(path, sha256, areas=areas)[1]


def locate_receipt(
    path: str | Path | None, sha256: str | None, *, areas: Iterable[Path] = ()
) -> tuple[Path, dict[str, Any]]:
    """The receipt recorded at ``path`` with ``sha256``: that file if it still holds those bytes, else its kept copy.

    A later resolve rewrites its Work Root's receipt, so the recorded path is a pointer,
    not the record (review round 2). The copy kept by content (``<area>/evidence/<sha256>.json``)
    is looked for in the Resolution Area the file at the path names, and in ``areas``.
    """
    if not path:
        raise AgreementError("no receipt is recorded")
    if not (isinstance(sha256, str) and len(sha256) == 64):
        raise AgreementError(f"{path} is recorded without its sha256, so it cannot be told from a later one")
    path = Path(path)
    candidates = [path]
    if path.is_file():
        try:
            named = json.loads(path.read_bytes()).get("resolution_area")
        except (ValueError, AttributeError):
            named = None
        if isinstance(named, str):
            candidates.append(Path(named) / "evidence" / f"{sha256}.json")
    candidates += [Path(area) / "evidence" / f"{sha256}.json" for area in areas]
    for candidate in candidates:
        if candidate.is_file():
            data = candidate.read_bytes()
            if hashlib.sha256(data).hexdigest() == sha256:
                try:
                    return candidate, json.loads(data)
                except ValueError as exc:
                    raise AgreementError(f"{candidate} is not JSON: {exc}") from exc
    found = (f"holds other bytes than its recorded sha256 {sha256}" if path.is_file()
             else f"is not on this host (recorded sha256 {sha256})")
    raise AgreementError(f"{path} {found}, and no copy kept by content was found")


def resolution_areas(root: Path | str | None = None) -> list[Path]:
    """Every Resolution Area under the resolution root: the one place a receipt's kept copy is looked for.

    ``root`` is a run's ``--resolution-root``; ``None`` takes the configured one
    (``resolution_area.resolution_root``: ``OPENGWASDB_RESOLUTION_ROOT``, then ``ogstores.yaml``,
    then the default). Generation, ``emit`` and ``bundle-check`` all look here, so a receipt the
    Work Root no longer holds is found by each of them or by none (#643 final review).
    """
    from manifest_generation.resolution_area import resolution_root

    base = Path(root) if root is not None else resolution_root()
    return sorted(path for path in base.iterdir() if path.is_dir()) if base.is_dir() else []


def receipt_collection(receipt: Mapping[str, Any]) -> str | None:
    """The Source Collection a receipt's records belong to: its Resolution Area's name (ADR 0036)."""
    area = receipt.get("resolution_area")
    return Path(area).name if isinstance(area, str) and area else None


# ---------------------------------------------------------------------------
# Reviewed builds
# ---------------------------------------------------------------------------


def _stated(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def reviewed_agreements(path: Path | None = None) -> list[dict[str, Any]]:
    """The reviewed comparisons, read whole and strictly; an empty list lets no build move."""
    path = path or REVIEWED_RESOLVERS
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AgreementError(f"the reviewed resolvers file {path} cannot be read as JSON ({exc})") from exc
    if not (isinstance(document, dict) and set(document) == {"schema", "reviews"}
            and document["schema"] == REVIEWED_RESOLVERS_SCHEMA and isinstance(document["reviews"], list)):
        raise AgreementError(f"the reviewed resolvers file {path} is not a {REVIEWED_RESOLVERS_SCHEMA} document")
    for index, review in enumerate(document["reviews"]):
        problem = confirmation_problem(review.get(CONFIRMED)) if isinstance(review, dict) else None
        if problem:
            raise AgreementError(f"the reviewed resolvers file {path} has a review {index} that {problem}; a review "
                                 "not confirmed by the owner may not move a build, so none does")
        builds = review.get("builds") if isinstance(review, dict) else None
        if not (isinstance(review, dict) and set(review) - {VARIANT_REFERENCE} == _REVIEW_KEYS
                and _stated(review["reviewed"]) and _stated(review["recorded"])
                and all(isinstance(review[key], list) and review[key] and all(_stated(item) for item in review[key])
                        for key in ("evidence", "not_covered"))
                and isinstance(builds, list) and len(builds) >= 2
                and all(isinstance(b, dict) and set(b) == _BUILD_KEYS and all(_stated(b[k]) for k in _BUILD_KEYS)
                        for b in builds)):
            raise AgreementError(
                f"the reviewed resolvers file {path} has a review {index} that does not state exactly "
                f"{sorted(_REVIEW_KEYS)}, at least two builds of {sorted(_BUILD_KEYS)}, and at least one item "
                "of evidence and one of what it does not cover"
            )
        if VARIANT_REFERENCE in review and not _variant_reference_stated(review):
            raise AgreementError(
                f"the reviewed resolvers file {path} has a review {index} whose {VARIANT_REFERENCE} does not state "
                "exactly 'from' and 'to', each another path and its sha256, for exactly two builds: the Store's, then the new one"
            )
    return document["reviews"]


def _variant_reference_stated(review: Mapping[str, Any]) -> bool:
    moved = review[VARIANT_REFERENCE]
    return bool(len(review["builds"]) == 2 and isinstance(moved, dict) and set(moved) == {"from", "to"}
            and all(isinstance(end, dict) and set(end) == {"path", "sha256"} and _stated(end["path"])
                    and isinstance(end["sha256"], str) and len(end["sha256"]) == 64 for end in moved.values())
            and moved["from"]["path"] != moved["to"]["path"])


def moves_variant_list(own: Mapping[str, Any], other: Mapping[str, Any] | str | None) -> bool:
    """Whether ``other`` (a receipt, or the list a config names) resolves against another variant list than ``own``."""
    return _variant_list(own) != (other if other is None or isinstance(other, str) else _variant_list(other))


def _variant_list(receipt: Mapping[str, Any]) -> str | None:
    settings = receipt_settings(receipt)
    named = [value for flag, value in zip(settings[:-1], settings[1:]) if flag == "--variant-reference"]
    if len(named) > 1:
        raise AgreementError("names more than one --variant-reference")
    return named[0] if named else None


def variant_lists(own: Mapping[str, Any], other: Mapping[str, Any] | str | None) -> tuple[str | None, str | None] | None:
    """The Store's variant list and ``other``'s where they differ, else ``None``: what a review must move."""
    if not moves_variant_list(own, other):
        return None
    return _variant_list(own), other if other is None or isinstance(other, str) else _variant_list(other)


def under_reviewed_reference(
    receipt: Mapping[str, Any], current: tuple[str, str | None], lists: tuple[str | None, str | None], *,
    path: Path | None = None,
) -> Mapping[str, Any]:
    """A Store's receipt as it reads under the variant list the review of ``current`` and ``lists`` moves it to.

    The engine refuses, before it reads a row, a variant list without the format marker, which the
    lists before 17 November 2026 lack. So a Store resolved against one can take no Increment
    unless the review that moves its build moves the list too. Such a review states both lists by
    path and checksum, and its evidence is the same Analyses resolved under both. The receipt must
    first read back with the list the review says it had: a receipt older than
    ``resolver_variant_reference_sha256`` is proven by the digest it stored, which binds that
    checksum. Every other setting, and the admission policy, is compared as before.
    """
    moved = _review_naming(receipt_build(receipt), current, lists=lists, what="the Store", now="the Increment",
                           path=path)[VARIANT_REFERENCE]
    before, after = moved["from"], moved["to"]
    contract = dict(receipt["contract"])
    if _variant_list(receipt) != before["path"] or contract.setdefault(
            "resolver_variant_reference", before["path"]) != before["path"] or contract.setdefault(
            "resolver_variant_reference_sha256", before["sha256"]) != before["sha256"]:
        raise AgreementError(f"was resolved against another variant list than the one the review moves ({before['path']})")
    _, files = read_back({**receipt, "contract": contract})
    if files[before["path"]] != before["sha256"]:
        raise AgreementError(f"was resolved against a {before['path']} of sha256 {files[before['path']]}, not the one the "
                             f"review moves ({before['sha256']})")
    argv = list(receipt["resolver"]["argv"])
    argv[argv.index("--variant-reference") + 1] = after["path"]
    contract |= {"resolver_variant_reference": after["path"], "resolver_variant_reference_sha256": after["sha256"]}
    resolver = {**receipt["resolver"], "argv": argv, "settings_formula": SETTINGS_FORMULA}
    changed = {**receipt, "contract": contract, "resolver": resolver}
    settings = receipt_settings(changed)
    resolver["settings_digest"] = settings_digest(settings, receipt_setting_files(changed, settings))
    return changed


def build_label(build: tuple[str, str | None]) -> str:
    return f"opengwasdb {build[0]} (resolver {str(build[1])[:12]})"


def review_sha256(review: Mapping[str, Any]) -> str:
    """The sha256 an Increment records for the review it moved under; the owner's mark is not part of it."""
    reviewed = {key: value for key, value in review.items() if key != CONFIRMED}
    return hashlib.sha256(json.dumps(reviewed, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _review_naming(
    recorded: tuple[str, str | None] | None, current: tuple[str, str | None], *,
    lists: tuple[str | None, str | None] | None, what: str, now: str,
    path: Path | None = None,
) -> dict[str, Any]:
    """The first review naming both builds that moves the variant list as ``lists`` does, or leaves it.

    One that moves the list names the builds in order, the Store's first, and holds that way only,
    from the one of ``lists`` to the other: two Stores of one build may have a list, and a review, each.
    One that leaves it is for an Increment resolved against the Store's own list.
    """
    if recorded is None:
        raise AgreementError(f"{what}'s receipt records no resolver build")
    for review in reviewed_agreements(path):
        named = [(b["opengwasdb_version"], b["opengwasdb_resolver_sha256"]) for b in review["builds"]]
        moved = review.get(VARIANT_REFERENCE)
        if (lists is None) != (moved is None) or (
                moved is not None and (moved["from"]["path"], moved["to"]["path"]) != lists):
            continue
        if {tuple(recorded), tuple(current)} <= set(named) if moved is None else named == [tuple(recorded), tuple(current)]:
            return review
    raise AgreementError(
        f"{what} was resolved by {build_label(recorded)} and {now} resolves with {build_label(current)}; no reviewed "
        f"comparison in {path or REVIEWED_RESOLVERS} names both builds as agreeing"
        f"{f' and moves the variant list from {lists[0]} to {lists[1]}' if lists else ''}, so the build may not move "
        "(ADR 0045 §1)"
    )


def build_review(
    recorded: tuple[str, str | None], current: tuple[str, str | None], *, what: str, now: str = "this release config",
    path: Path | None = None, lists: tuple[str | None, str | None] | None = None,
) -> dict[str, Any] | None:
    """``None`` when the build is unchanged; else the reviewed comparison naming both builds as agreeing.

    ``lists`` (:func:`variant_lists`): the two also resolve against different variant lists, so
    only a review that moves the one to the other will do. Refuses, naming both builds, when no such review names them together.
    """
    if tuple(recorded) == tuple(current):
        return None
    review = _review_naming(recorded, current, lists=lists, what=what, now=now, path=path)
    return {
        "recorded": review["recorded"], "sha256": review_sha256(review),
        "from": {"opengwasdb_version": recorded[0], "opengwasdb_resolver_sha256": recorded[1]},
        "to": {"opengwasdb_version": current[0], "opengwasdb_resolver_sha256": current[1]},
    }


# ---------------------------------------------------------------------------
# The one check
# ---------------------------------------------------------------------------


def _by_flag(settings: Sequence[str]) -> dict[str, list[str]]:
    flags: dict[str, list[str]] = {}
    flag = ""
    for token in settings:
        if token.startswith("--"):
            flag = token
            flags.setdefault(flag, [])
        else:
            flags.setdefault(flag, []).append(token)
    return flags


def settings_changes(
    own: Sequence[str], own_files: Mapping[str, str], other: Sequence[str], files: Mapping[str, str]
) -> list[str]:
    """Each setting in which ``other`` differs from ``own``, flag by flag, then each file by content."""
    mine, theirs = _by_flag(own), _by_flag(other)
    changes = [
        f"{flag} {' '.join(theirs.get(flag, [])) or 'absent'} (the Store: {' '.join(mine.get(flag, [])) or 'absent'})"
        for flag in dict.fromkeys([*mine, *theirs]) if mine.get(flag) != theirs.get(flag)
    ]
    changes += [
        f"file {path} has sha256 {files.get(path) or 'absent'} (the Store: {own_files.get(path) or 'absent'})"
        for path in dict.fromkeys([*own_files, *files]) if own_files.get(path) != files.get(path)
    ]
    return changes or ["the order of its settings"]


def _pinned(key: str, value: Any) -> Any:
    if key == "af_references" and isinstance(value, list):
        return sorted((r.get("ancestry"), r.get("resource_id"), r.get("sha256")) for r in value if isinstance(r, Mapping))
    return value


def destination_receipt(release: Mapping[str, Any], *, areas: Iterable[Path] = ()) -> dict[str, Any] | None:
    """The receipt a Store's rows were resolved under, read by its recorded bytes; ``None`` if it names none."""
    snapshot = release.get("source_snapshot") if isinstance(release.get("source_snapshot"), Mapping) else {}
    if not snapshot.get("resolver_receipt"):
        return None
    return read_receipt(snapshot["resolver_receipt"], snapshot.get("resolver_receipt_sha256"), areas=areas)


def pinned_policy_digest(release: Mapping[str, Any], receipt: Mapping[str, Any]) -> str | None:
    """The shared policy a Store holds its additions to: its receipt's, else its shared declaration's."""
    contract = receipt.get("contract") if isinstance(receipt.get("contract"), Mapping) else {}
    if contract.get("shared_policy_digest"):
        return str(contract["shared_policy_digest"])
    declared = release.get("shared_hybrid")
    if isinstance(declared, Mapping) and declared.get("policy_digest"):
        return str(declared["policy_digest"])
    return None


def agreement_errors(
    release: Mapping[str, Any],
    destination: Mapping[str, Any],
    receipts: Sequence[tuple[str, Mapping[str, Any]]],
    *,
    declared_review: Mapping[str, Any] | None = None,
    reviews_path: Path | None = None,
) -> tuple[list[str], dict[str, Any] | None]:
    """Each way the receipts behind an Increment's rows disagree with its Store's, and the build review used.

    ``release`` is the Store's ``release.yaml``, ``destination`` the receipt its rows were
    resolved under, and ``receipts`` each contributing receipt with a label naming it.
    ``declared_review`` is the Increment's ``resolver.build_review``: where a build moved it
    must be the review that names both builds.
    """
    shared = isinstance(release.get("shared_hybrid"), Mapping)
    own_build = receipt_build(destination)
    policy = pinned_policy_digest(release, destination)
    errors: list[str] = []
    if shared and policy is None:
        errors.append("the Store is declared a shared Hybrid, but neither its receipt nor release.yaml's "
                      "shared_hybrid.policy_digest pins the admission policy its rows met (ADR 0046 §2)")
    review: dict[str, Any] | None = None
    moved = False
    resolved: dict[tuple[Any, str | None], str] = {}
    for label, receipt in receipts:
        try:
            settings, files = read_back(receipt)
            build = receipt_build(receipt)
            lists = variant_lists(destination, receipt) if build is not None and build != own_build else None
            resolved.setdefault((build, _variant_list(receipt)), label)
        except AgreementError as exc:
            errors.append(f"{label} {exc}")
            continue
        try:
            store = under_reviewed_reference(destination, build, lists, path=reviews_path) if lists and build else destination
            own_settings, own_files = read_back(store)
        except AgreementError as exc:
            errors.append(f"the Store's receipt, against {label}: {exc}")
            continue
        own_contract = store.get("contract") if isinstance(store.get("contract"), Mapping) else {}
        if (settings, files) != (own_settings, own_files):
            errors.append(f"{label} was resolved under other settings than the Store ("
                          f"{'; '.join(settings_changes(own_settings, own_files, settings, files))}); a new setting "
                          "is a new Store id (ADR 0045 §1)")
        contract = receipt.get("contract") if isinstance(receipt.get("contract"), Mapping) else {}
        for key in PINNED_CONTRACT_KEYS:
            if key == "shared_policy_digest":
                continue
            if (key in own_contract or key in ABSENCE_IS_POLICY) and _pinned(key, contract.get(key)) != _pinned(
                    key, own_contract.get(key)):
                errors.append(f"{label} admits otherwise than the Store: {key} is {_pinned(key, contract.get(key))!r}, "
                              f"the Store's receipt records {_pinned(key, own_contract.get(key))!r}")
        if policy is not None and contract.get("shared_policy_digest") != policy:
            errors.append(f"{label} admits under shared policy {contract.get('shared_policy_digest')!r}, not the "
                          f"{policy} the Store pins (ADR 0046 §2)")
        if not shared and receipt_collection(receipt) != receipt_collection(destination):
            errors.append(f"{label} was resolved for Source Collection {receipt_collection(receipt)!r}, and the Store "
                          f"takes rows only from its own, {receipt_collection(destination)!r} (ADR 0046 §1)")
        if build is None or own_build is None:
            errors.append(f"{label} or the Store's receipt records no resolver build")
            continue
        moved = moved or tuple(build) != tuple(own_build)
        try:
            found = build_review(own_build, build, what="the Store", now=label, path=reviews_path, lists=lists)
        except AgreementError as exc:
            errors.append(str(exc))
            continue
        if found is not None:
            if review is not None and review != found:
                errors.append(f"{label} moves the build otherwise than another receipt of the Increment")
            review = found
    if len(resolved) > 1:
        errors.append("one Increment is resolved by one build against one variant list, and these differ: " + "; ".join(
            f"{label} by {build_label(build) if build else 'an unrecorded build'} against {listed or 'no list'}"
            for (build, listed), label in resolved.items()))
    if review is not None and declared_review is not None and dict(declared_review) != review:
        errors.append(f"the Increment declares build_review {dict(declared_review)!r}, but the review naming its "
                      f"builds is {review!r}")
    elif review is not None and declared_review is None:
        errors.append(f"the Increment's rows were resolved by {review['to']['opengwasdb_version']}, not the Store's "
                      f"{review['from']['opengwasdb_version']}, and it declares no resolver.build_review")
    elif not moved and declared_review is not None:
        errors.append("the Increment declares a resolver.build_review, but no receipt behind it moves the build")
    return errors, review


def increment_receipts(snapshot: Mapping[str, Any], *, areas: Iterable[Path] = ()) -> list[tuple[str, dict[str, Any]]]:
    """Each receipt an Increment's ``source_snapshot`` names, read by its recorded bytes."""
    areas = list(areas)
    listed = snapshot.get("sources")
    entries = listed if isinstance(listed, list) else [snapshot]
    found = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        label = f"the receipt of {entry.get('source_collection_id') or 'its Source Collection'}"
        found.append((label, read_receipt(entry.get("resolver_receipt"), entry.get("resolver_receipt_sha256"),
                                          areas=areas)))
    return found


def increment_agreement_errors(
    release: Mapping[str, Any], declaration: Mapping[str, Any], *, areas: Iterable[Path] = (),
    reviews_path: Path | None = None,
) -> list[str]:
    """:func:`agreement_errors` for an Increment as declared: the receipts its ``source_snapshot`` names.

    Nothing to check for a Store whose ``release.yaml`` names no receipt (a hand-made or
    pre-Manifest-Generation bundle) or an Increment that adds no rows; every other one
    must name readable receipts.
    """
    areas = list(areas)
    snapshot = declaration.get("source_snapshot")
    if not isinstance(snapshot, Mapping):
        return []
    try:
        destination = destination_receipt(release, areas=areas)
    except AgreementError as exc:
        return [f"the Store's receipt: {exc}"]
    if destination is None:
        return []
    try:
        receipts = increment_receipts(snapshot, areas=areas)
    except AgreementError as exc:
        return [f"the Increment's receipt: {exc}"]
    if not receipts:
        return ["the Increment names no Resolution Receipt behind its rows"]
    resolver = declaration.get("resolver") if isinstance(declaration.get("resolver"), Mapping) else {}
    errors, _review = agreement_errors(release, destination, receipts, declared_review=resolver.get("build_review"),
                                       reviews_path=reviews_path)
    return errors


__all__ = [
    "ABSENCE_IS_POLICY",
    "AgreementError",
    "PINNED_CONTRACT_KEYS",
    "REVIEWED_RESOLVERS",
    "REVIEWED_RESOLVERS_SCHEMA",
    "SETTINGS_FORMULA",
    "agreement_errors",
    "build_label",
    "build_review",
    "destination_receipt",
    "increment_agreement_errors",
    "increment_receipts",
    "locate_receipt",
    "moves_variant_list",
    "pinned_policy_digest",
    "read_back",
    "read_receipt",
    "receipt_build",
    "receipt_collection",
    "receipt_setting_files",
    "receipt_settings",
    "resolution_areas",
    "review_sha256",
    "reviewed_agreements",
    "settings_changes",
    "settings_digest",
    "under_reviewed_reference",
    "variant_lists",
]
