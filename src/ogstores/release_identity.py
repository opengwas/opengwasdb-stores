"""Release identity: the `release_id` a release's Store takes, and the ones it may not claim (#627).

A Store id names a sequence of Store Releases, each with its own `release_id`
(ADR 0004, as ADR 0045 amends it). A served `release_id` names one content for
good: the ruling on #625 (ADR 0045, amendment of 17 Dec 2026) keeps the Store
and Analysis IDs through a correction or a corrected rebuild, and gives the
changed data a fresh `release_id`. This module is the one owner of:

- **Allocation.** `release_id` is what `plan` passes as `--release-id`: the
  Store id for a release's first Store, that with `-completed` for the Store
  a release completes itself (ADR 0037). A Build Recipe that rebuilds a
  served release declares `release_revision: N` (N >= 2), and its Stores are
  `<store-id>-rN` and `<store-id>-rN-completed`. A recipe without it keeps the
  identities it always had.
- **Agreement.** `verify_candidate` holds the Store a phase is about to
  publish to its plan: the one `--release-id` its record ran with, and the
  `store_id`, `release_id`, Hybrid Dense Component and completion lineage
  the engine's `info` reports. The verified identity and fingerprint bind
  the publication marker, and `verify_staged` checks them again on recovery.
- **Collision.** `served` lists every `release_id` the Store has served, from
  its registered Validation Record, each archived one and each archived
  Store. `require_unclaimed` refuses any of them: there is no exception for
  "the same content", because the engine's fingerprint does not hash plane
  bytes. An archive whose record cannot be read refuses.
- **Producer evidence.** A Hybrid completion is started, reused or
  published only on positive evidence (`require_reviewed_producer`,
  `require_completion_evidence`): an engine reviewed for the intended rule,
  the start record, and a producer receipt whose configuration, inputs and
  output match their actual bytes. No engine offers the receipt or
  `info --content-digest` yet (opengwas/opengwasdb#596), so every Hybrid
  completion refuses until one does.
- **Lookup.** `resolve` finds the Store a pinned `(store_id, release_id)`
  names, live or archived, and refuses rather than return another release.

Nothing here opens a Store: `store_info` is the engine reader (ADR 0023).
Inputs that are not Stores are hashed here, byte for byte.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ogstores import engine, paths
from ogstores.bundle import (
    COMPLETED_RELEASE_SUFFIX,
    Bundle,
    record_release_ids,
    registered_release_id,
)
from ogstores.store_info import CONTENT_DIGEST_FLAG, Runner, store_info

#: The Build Recipe key that gives a rebuild fresh release identities.
REVISION_KEY: str = "release_revision"
_REVISION = re.compile(r"^(?P<store>OGS-\d{5})-r(?P<n>[0-9]+)(?:" + re.escape(COMPLETED_RELEASE_SUFFIX) + ")?$")

#: The command that resumes an interrupted `complete-dense` from its checkpoint.
RESUMED_COMPLETION: str = "complete-dense-resume"
#: The completion rule #587 rules: the reference N is each Analysis's largest stored N
#: (opengwasdb ADR 0116 decision 2, as amended 14 Dec 2026).
REFERENCE_N_RULE: str = "opengwasdb.completion.reference-n.largest-stored-n"
#: The rule each gated completion command must have applied.
INTENDED_RULES: Mapping[str, str] = {"complete-hybrid": REFERENCE_N_RULE}
#: The engine commits reviewed as applying each rule. None yet: no engine records
#: the rule it applied (opengwas/opengwasdb#596), so none can be reviewed for it.
REVIEWED_PRODUCERS: Mapping[str, frozenset[str]] = {REFERENCE_N_RULE: frozenset()}
#: Where a Store-producing completion states what it did: `info`'s `provenance`.
RECEIPT_KEY: str = "producer_receipt"
#: A Store's directory name ends so (`paths.store_path`).
STORE_SUFFIX: str = ".opengwasdb"
#: The digest of an input that is not a Store, as the receipt and this module compute it.
INPUT_DIGEST_ALGORITHM: str = "ogstores-content-sha256-v1"

_NEEDS_596 = (
    "No engine yet offers this evidence: opengwas/opengwasdb#596 is asked for a producer "
    f"receipt in `info`'s provenance.{RECEIPT_KEY} (rule, engine_commit, argv, inputs, "
    f"output) and `info {CONTENT_DIGEST_FLAG}`, a digest of every byte of a Store. "
    "Nothing was started, reused, deleted or published; keep any output as it is."
)


class ReleaseIdentityError(ValueError):
    """An identity disagrees or is served, evidence is missing, or a pinned release does not resolve."""


def revision(bundle: Bundle) -> int | None:
    """The recipe's declared `release_revision`, or None for a release's first identities."""
    value = bundle.build.get(REVISION_KEY)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 2:
        raise ReleaseIdentityError(
            f"Bundle {bundle.store_id}: build.yaml {REVISION_KEY} must be a whole number of 2 or more, "
            f"got {value!r}. A release's first Stores take no revision; a rebuild that must not "
            "claim a served release_id declares the next one (#627)."
        )
    return value


def release_id(bundle: Bundle, *, completed: bool) -> str:
    """The `release_id` `plan` passes for the bundle's first Store, or the Store it completes itself."""
    rev = revision(bundle)
    base = bundle.store_id if rev is None else f"{bundle.store_id}-r{rev}"
    return f"{base}{COMPLETED_RELEASE_SUFFIX}" if completed else base


def phase_release_id(bundle: Bundle, phase: str) -> str:
    """The `release_id` the Store a phase publishes carries: `completion` is the self-completed one."""
    return release_id(bundle, completed=phase == "completion")


def release_id_args(argv: Sequence[str]) -> list[str]:
    """Every `--release-id` value an argv passes, in order."""
    found = []
    for i, token in enumerate(argv):
        if token == "--release-id" and i + 1 < len(argv):
            found.append(argv[i + 1])
        elif token.startswith("--release-id="):
            found.append(token.split("=", 1)[1])
    return found


def _info(store: Path, runner: Runner | None, *, what: str, **flags: bool) -> Mapping[str, Any]:
    try:
        return store_info(store, runner, **flags)
    except (OSError, ValueError) as exc:
        raise ReleaseIdentityError(f"`opengwasdb info` cannot report {what} ({store}): {exc}") from exc


def identity_of(info: Mapping[str, Any]) -> dict[str, Any] | None:
    """`{"release_id", "fingerprint"}` from an `info --fingerprint` answer, or None when it lacks either."""
    fingerprint = info.get("fingerprint")
    if isinstance(info.get("release_id"), str) and isinstance(fingerprint, Mapping) and fingerprint.get("sha256"):
        return {"release_id": info["release_id"], "fingerprint": dict(fingerprint)}
    return None


# -- agreement ---------------------------------------------------------------------------


def verify_candidate(
    bundle: Bundle, phase: str, candidate: Path, record: Mapping[str, Any], *, runner: Runner | None = None
) -> dict[str, Any]:
    """The verified identity of the Store `phase` publishes: plan, record and engine agree.

    Returns `{"release_id", "fingerprint"}` for the publication marker.
    """
    planned = phase_release_id(bundle, phase)
    where = f"{bundle.store_id}'s {phase} phase"
    argv = list(record.get("argv") or [])
    # A resumed completion takes every parameter from its checkpoint, which its
    # start record held to the planned argv (`run.resume_argv_for_completion`).
    ran = release_id_args(record.get("planned_argv") or [] if argv[1:2] == [RESUMED_COMPLETION] else argv)
    if ran != [planned]:
        raise ReleaseIdentityError(
            f"Cannot publish {where}: its Store-producing record ran with --release-id {ran}, not exactly "
            f"[{planned!r}] as planned. Nothing was published."
        )
    info = _info(candidate, runner, what="the staged Store's identity", fingerprint=True)
    problems = []
    if info.get("store_id") not in {bundle.store_id, bundle.derived_from} - {None}:
        problems.append(f"store_id {info.get('store_id')!r}")
    if info.get("release_id") != planned:
        problems.append(f"release_id {info.get('release_id')!r}")
    identity = identity_of(info)
    if identity is None:
        problems.append("no content fingerprint")
    if bundle.layout == "hybrid":
        dense = _info(candidate / "dense", runner, what="the Dense Component's identity")
        if dense.get("release_id") != planned:
            problems.append(f"a Dense Component with release_id {dense.get('release_id')!r}")
        if phase == "completion":
            parent = phase_release_id(bundle, "build")
            provenance = info.get("provenance") if isinstance(info.get("provenance"), Mapping) else {}
            if provenance.get("source_release_id") != parent:
                problems.append(f"lineage source_release_id {provenance.get('source_release_id')!r}, not {parent!r}")
    if problems or identity is None:
        raise ReleaseIdentityError(
            f"Cannot publish {where}: the plan and its record name release {planned}, but `opengwasdb info` "
            f"reports {'; '.join(problems)} for {candidate}. Nothing was published."
        )
    return identity


def staged_identity(candidate: Path, *, runner: Runner | None = None) -> dict[str, Any]:
    """`{"release_id", "fingerprint"}` as the engine reports them for a staged Store, for a marker."""
    identity = identity_of(_info(candidate, runner, what="the staged Store's identity", fingerprint=True))
    if identity is None:
        raise ReleaseIdentityError(f"`opengwasdb info` reports no release_id or fingerprint for {candidate}")
    return identity


def verify_staged(marker_identity: Any, candidate: Path, *, runner: Runner | None = None) -> None:
    """Refuse to publish a staged Store that is not the one its marker verified (#627)."""
    if not isinstance(marker_identity, Mapping) or not marker_identity.get("release_id"):
        raise ReleaseIdentityError(
            f"the publication marker records no verified identity for {candidate}, so what it would publish "
            "cannot be checked"
        )
    now = staged_identity(candidate, runner=runner)
    if now != dict(marker_identity):
        raise ReleaseIdentityError(
            f"{candidate} is not the Store the marker verified: it reports {now['release_id']} "
            f"(fingerprint {now['fingerprint'].get('sha256')}), the marker {marker_identity.get('release_id')} "
            f"(fingerprint {(marker_identity.get('fingerprint') or {}).get('sha256')})"
        )


# -- collision ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Served:
    """A `release_id` a Store served, and the evidence that says so."""

    release_id: str
    evidence: Path
    archived: bool


def _read_record(path: Path) -> Mapping[str, Any] | None:
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(loaded, Mapping):
        raise ReleaseIdentityError(f"{path} is not a Validation Record mapping; its served release_ids are unknown")
    return loaded


def _archives(store_id: str, root: Path | str) -> list[Path]:
    replaced = paths.store_dir(store_id, root=root) / paths.REPLACED_DIRNAME
    return sorted(replaced.iterdir()) if replaced.is_dir() else []


def served(bundle: Bundle, artifact_root: Path | str, *, runner: Runner | None = None) -> list[Served]:
    """Every `release_id` the Store served: its registered record's, then each archive's.

    An archive names its Validation Record's ids, and its Store's own as
    `info` reports it. An archive without a readable record refuses: an
    unknown history is never read as an empty one.
    """
    found: list[Served] = []
    registered = bundle.root / "validation.yaml"
    _read_record(registered)
    if registered_release_id(bundle) is not None:
        found.extend(Served(r, registered, False) for r in record_release_ids(bundle, bundle.validation))
    for archive in _archives(bundle.store_id, artifact_root):
        record_p = archive / "validation.yaml"
        record = _read_record(record_p)
        if record is None:
            raise ReleaseIdentityError(
                f"{archive} holds no readable validation.yaml, so the release_ids it served are unknown. "
                "Restore its record by hand before publishing anything for this Store; nothing was changed."
            )
        found.extend(Served(r, record_p, True) for r in record_release_ids(bundle, record))
        store = archive / paths.store_path(bundle.store_id).name
        if store.is_dir():
            reported = _info(store, runner, what="an archived Store's identity").get("release_id")
            if not isinstance(reported, str) or not reported:
                raise ReleaseIdentityError(f"`opengwasdb info` reports no release_id for the archived Store {store}")
            found.append(Served(reported, store, True))
    return found


def next_revision(bundle: Bundle, claimed: Iterable[Served]) -> int:
    """The smallest revision above every one the Store has served or declares."""
    used = [revision(bundle) or 1]
    for entry in claimed:
        match = _REVISION.match(entry.release_id)
        if match and match.group("store") == bundle.store_id:
            used.append(int(match.group("n")))
    return max(used) + 1


def require_unclaimed(
    bundle: Bundle, artifact_root: Path | str, candidate_id: str, *, runner: Runner | None = None
) -> None:
    """Refuse to publish a Store as `candidate_id` when the Store has served that `release_id`."""
    history = served(bundle, artifact_root, runner=runner)
    claims = [entry for entry in history if entry.release_id == candidate_id]
    if not claims:
        return
    where = "; ".join(f"{'archived' if e.archived else 'registered'} in {e.evidence}" for e in claims)
    raise ReleaseIdentityError(
        f"Cannot publish {bundle.store_id} as release {candidate_id}: the Store has already served it "
        f"({where}). A served release_id names one content for good (ADR 0045, amendment of 17 Dec 2026). "
        f"Nothing was replaced or published. If this rebuild is approved, declare `{REVISION_KEY}: "
        f"{next_revision(bundle, history)}` in {bundle.root / 'build.yaml'} so its Stores take fresh "
        "release_ids."
    )


# -- producer evidence -------------------------------------------------------------------


def require_reviewed_producer(command: str, commit: Any, *, use: str) -> str | None:
    """The rule `command` must apply, when its engine is reviewed for it; None for an ungated command."""
    rule = INTENDED_RULES.get(command)
    if rule is None:
        return None
    reviewed = REVIEWED_PRODUCERS.get(rule, frozenset())
    if not (isinstance(commit, str) and engine.is_exact_commit_hash(commit) and commit in reviewed):
        raise ReleaseIdentityError(
            f"Cannot {use}: `{command}` must apply {rule}, and opengwasdb {commit} is not an engine reviewed "
            f"as applying it (release_identity.REVIEWED_PRODUCERS). {_NEEDS_596}"
        )
    return rule


def content_digest(path: Path) -> str:
    """`INPUT_DIGEST_ALGORITHM` of an input that is not a Store: a file's bytes, or every file under a directory."""
    if path.is_symlink():
        raise ReleaseIdentityError(f"{path} is a symbolic link; an input's content is read only from its own bytes")
    if path.is_file():
        return _file_sha256(path)
    if not path.is_dir():
        raise ReleaseIdentityError(f"{path} is neither a file nor a directory; its content is unknown")
    lines = []
    for dirpath, dirnames, filenames in os.walk(path):
        for name in [*filenames, *dirnames]:
            member = Path(dirpath, name)
            if member.is_symlink():
                raise ReleaseIdentityError(f"{member} is a symbolic link inside the input {path}")
            if member.is_file():
                lines.append(f"{member.relative_to(path).as_posix()}\0{_file_sha256(member)}\n")
    return hashlib.sha256("".join(sorted(lines)).encode()).hexdigest()


def _canonical(entry: Any) -> str:
    return json.dumps(entry, sort_keys=True, default=str)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def input_evidence(inputs: Iterable[Path | str], *, runner: Runner | None = None) -> list[dict[str, Any]]:
    """`[{path, digest}]` for each input: a Store's digest of every byte from the engine, any other's own bytes.

    A Store is read only by the engine (ADR 0023), and no engine yet gives
    that digest (`CONTENT_DIGEST_FLAG`), so an input Store refuses here.
    """
    evidence = []
    for item in inputs:
        path = Path(item)
        if path.name.endswith(STORE_SUFFIX):
            try:
                digest = store_info(path, runner, content_digest=True).get("content_digest")
            except (OSError, ValueError) as exc:
                raise ReleaseIdentityError(
                    f"`opengwasdb info` gives no content digest for the input Store {path} ({exc}). {_NEEDS_596}"
                ) from exc
            if not isinstance(digest, Mapping) or not digest.get("sha256"):
                raise ReleaseIdentityError(f"`opengwasdb info` gives no content digest for the input Store {path}. {_NEEDS_596}")
            evidence.append({"path": str(path), "digest": dict(digest)})
        else:
            evidence.append({"path": str(path), "digest": {"algorithm": INPUT_DIGEST_ALGORITHM, "sha256": content_digest(path)}})
    return evidence


def require_same_inputs(started: Mapping[str, Any], inputs: Iterable[Path | str], *, use: str, runner: Runner | None = None) -> None:
    """Refuse to `use` a checkpoint unless every input is the content its start record names.

    The start record names its inputs' content (`input_evidence`) or why it
    could not; either way, unknown or changed content refuses, and the
    checkpoint is left where it is.
    """
    recorded = started.get("inputs")
    if not isinstance(recorded, list):
        why = started.get("inputs_unverified") or "it was written before inputs were recorded"
        raise ReleaseIdentityError(
            f"Cannot {use}: its start record does not name its inputs' content ({why}). Nothing was resumed "
            "or deleted; the checkpoint is kept."
        )
    try:
        now = input_evidence(inputs, runner=runner)
    except ReleaseIdentityError as exc:
        raise ReleaseIdentityError(f"Cannot {use}: {exc}") from exc
    changed = [e["path"] for e in now if e not in recorded] + [
        str(e.get("path")) for e in recorded if e not in now
    ]
    if changed:
        raise ReleaseIdentityError(
            f"Cannot {use}: its inputs are not the content it started from ({', '.join(dict.fromkeys(changed))}). "
            "Nothing was resumed or deleted; the checkpoint is kept."
        )


def require_completion_evidence(
    store_id: str, root: Path | str, record: Mapping[str, Any], candidate: Path, *, runner: Runner | None = None
) -> None:
    """Refuse a gated completion's output unless every piece of producer evidence is positive.

    The record's engine is reviewed for the intended rule; its start record
    names the same plan and engine; and the receipt the output carries names
    that rule, engine and configuration, an output digest equal to the
    engine's digest of every byte now, and for each recorded input a digest
    equal to its content now. A validator's engine plays no part.
    """
    argv = list(record.get("argv") or [])
    command = argv[1] if len(argv) > 1 else ""
    use = f"reuse or publish {store_id}'s {command} output ({candidate})"
    commit = record.get("opengwasdb_rev")
    rule = require_reviewed_producer(command, commit, use=use)
    if rule is None:
        return

    def refuse(why: str) -> ReleaseIdentityError:
        return ReleaseIdentityError(f"Cannot {use}: {why}. Nothing was reused, deleted or published.")

    if record.get("success") is not True:
        raise refuse("its record does not show success")
    start = record.get("start")
    if not isinstance(start, Mapping) or start.get("planned_argv") != record.get("planned_argv") or (
        start.get("opengwasdb_rev") != commit
    ):
        raise refuse("its record carries no start record naming the same plan and engine")
    if not candidate.is_dir():
        raise refuse("the output it describes is not there")
    try:
        info = store_info(candidate, runner, content_digest=True)
    except (OSError, ValueError) as exc:
        raise ReleaseIdentityError(f"Cannot {use}: `opengwasdb info` gives no content digest ({exc}). {_NEEDS_596}") from exc
    provenance = info.get("provenance") if isinstance(info.get("provenance"), Mapping) else {}
    receipt = provenance.get(RECEIPT_KEY)
    if not isinstance(receipt, Mapping):
        raise ReleaseIdentityError(f"Cannot {use}: the Store carries no producer receipt. {_NEEDS_596}")
    if receipt.get("rule") != rule or receipt.get("engine_commit") != commit:
        raise refuse(f"its receipt names rule {receipt.get('rule')!r} by {receipt.get('engine_commit')!r}, "
                     f"not {rule} by {commit}")
    if receipt.get("argv") != argv[1:]:
        raise refuse("its receipt names another configuration than the record ran")
    output = info.get("content_digest")
    if not isinstance(output, Mapping) or not output.get("sha256") or receipt.get("output") != dict(output):
        raise refuse("its content now differs from the output its receipt names")
    stated = receipt.get("inputs")
    now = input_evidence(record.get("inputs") or [], runner=runner)
    if not isinstance(stated, list) or sorted(map(_canonical, stated)) != sorted(map(_canonical, now)):
        raise refuse("its receipt does not name exactly the inputs the record read, at their content now")
    if start.get("inputs") != now:
        raise refuse("its start record does not name its inputs at their content now")


# -- lookup ------------------------------------------------------------------------------


def _addition_predecessors(bundle: Bundle, root: Path | str) -> set[Path]:
    """The archives an in-place addition replaced: earlier states of the release that replaced them (ADR 0044)."""
    records = [bundle.validation] if isinstance(bundle.validation, Mapping) else []
    for archive in _archives(bundle.store_id, root):
        record = _read_record(archive / "validation.yaml")
        if record is not None:
            records.append(record)
    return {
        Path(str(entry["replaced_archive"])).resolve()
        for record in records for entry in record.get("post_additions") or []
        if isinstance(entry, Mapping) and entry.get("replaced_archive")
    }


def resolve(bundle: Bundle, pinned: str, artifact_root: Path | str, *, runner: Runner | None = None) -> Path:
    """The Store a pinned `(store_id, release_id)` names: the live one, or an archived one.

    Each candidate is identified by `info`, never by where it lies. The live
    Store wins when it reports the pin; an archive an in-place addition
    replaced is an earlier state of the release that replaced it, so it is
    passed over for the later state. Otherwise exactly one Store must report
    the pin; none, or more than one, refuses.
    """
    store_id = bundle.store_id
    live = paths.store_path(store_id, root=artifact_root)
    candidates = [live, *(archive / live.name for archive in _archives(store_id, artifact_root))]
    matches: list[Path] = []
    for store in candidates:
        if not store.is_dir():
            continue
        reported = _info(store, runner, what="a Store's identity")
        if reported.get("store_id") not in {store_id, bundle.derived_from} - {None}:
            raise ReleaseIdentityError(f"{store} reports store_id {reported.get('store_id')!r}, not {store_id}")
        if reported.get("release_id") == pinned:
            matches.append(store)
    if live in matches:
        return live
    if len(matches) > 1:
        earlier = _addition_predecessors(bundle, artifact_root)
        later = [m for m in matches if m.parent.resolve() not in earlier]
        matches = later if len(later) == 1 else matches
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ReleaseIdentityError(
            f"{store_id} release {pinned} is neither the live Store nor an archived one under "
            f"{paths.store_dir(store_id, root=artifact_root)}: the pin does not resolve, and no other "
            "release is read in its place."
        )
    raise ReleaseIdentityError(
        f"{store_id} release {pinned} is reported by more than one Store ({', '.join(map(str, matches))}): "
        "the pin is ambiguous, and neither is read."
    )


__all__ = [
    "INPUT_DIGEST_ALGORITHM",
    "INTENDED_RULES",
    "RECEIPT_KEY",
    "REFERENCE_N_RULE",
    "REVIEWED_PRODUCERS",
    "REVISION_KEY",
    "ReleaseIdentityError",
    "Served",
    "content_digest",
    "identity_of",
    "input_evidence",
    "next_revision",
    "phase_release_id",
    "release_id",
    "release_id_args",
    "require_completion_evidence",
    "require_reviewed_producer",
    "require_same_inputs",
    "require_unclaimed",
    "resolve",
    "revision",
    "served",
    "staged_identity",
    "verify_candidate",
    "verify_staged",
]
