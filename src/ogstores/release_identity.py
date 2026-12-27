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
  its registered Validation Record, the live Store, each archived record and
  each archived Store. `require_unclaimed` refuses any of them: there is no exception for
  "the same content", because the engine's fingerprint does not hash plane
  bytes. An archive whose record cannot be read refuses.
- **Producer evidence.** A gated completion (`INTENDED_RULES`) and every
  later step of its phase are bound to evidence (`bind_evidence`). The
  release workflow records it in each step's own record (`run.execute_step`),
  never in the Store and never from the validator: the producer starts only
  under an engine the review receipt (`REVIEW_RECEIPT`) names for the rule,
  never one the lock merely names, reads its inputs'
  content before and after, and records the digest of what it left; each
  later step records the content it received and left. Acceptance, a
  retry's preflight and the publication marker hold the staged Store to
  that chain (`require_sequence_evidence`, `verify_staged`). A Store's
  content is the engine's digest of every byte (`store_digest`,
  `info --content-digest`); an engine without it cannot evidence a gated
  completion, which then refuses, keeping any output. Equal digests say two
  snapshots are the same bytes, not that the bytes are right: that remains
  the validation's and opengwas/opengwasdb#596's.
- **Lookup.** `read_pinned` gives the Store a pinned `(store_id, release_id)`
  names, live or archived, under that Store's release lock for as long as it
  is read, and refuses rather than give another release.

Nothing here opens a Store: `store_info` is the engine reader (ADR 0023).
Inputs that are not Stores are hashed here, byte for byte.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml

from ogstores import engine, paths
from ogstores.owner_confirmation import CONFIRMED, confirmation_problem
from ogstores.bundle import (
    COMPLETED_RELEASE_SUFFIX,
    NOT_IMPUTED_SIDECAR,
    STORE_PRODUCING_STEPS,
    Bundle,
    bound_not_imputed,
    not_imputed_binding,
    record_release_ids,
    registered_release_id,
)
from ogstores.store_info import CONTENT_DIGEST_FLAG, Runner, store_info

#: The Build Recipe key that gives a rebuild fresh release identities.
REVISION_KEY: str = "release_revision"
_REVISION = re.compile(r"^(?P<store>OGS-\d{5})-r(?P<n>[0-9]+)(?:" + re.escape(COMPLETED_RELEASE_SUFFIX) + ")?$")

#: The command that resumes an interrupted `complete-dense` from its checkpoint.
RESUMED_COMPLETION: str = "complete-dense-resume"
#: `{completion command: the command that resumes it from its checkpoint}`: a
#: resumed completion takes every parameter from its checkpoint, which its start
#: record held to the planned argv (`run.resume_argv_for_completion`).
RESUMED_COMPLETIONS: Mapping[str, str] = MappingProxyType({
    "complete-dense": RESUMED_COMPLETION,
    "complete-hybrid": "complete-hybrid-resume",
})
#: The completion rule #587 rules (opengwasdb ADR 0116 decision 2, as amended 14 Dec 2026):
#: an Analysis that keeps per-variant N has as its reference N the largest N it stores;
#: any other Analysis keeps its recorded `sample_size`.
REFERENCE_N_RULE: str = "opengwasdb.completion.reference-n.largest-stored-n"
#: The rule each gated completion command must have applied, by the command the plan names.
INTENDED_RULES: Mapping[str, str] = {"complete-hybrid": REFERENCE_N_RULE}
#: The one place an engine is allowed to produce under a rule: a receipt of the
#: exact commits reviewed as applying it, and of what each review checked. It is a
#: record of a review, so it may name a commit `pixi.lock` also names (#253); the
#: lock says which engine runs, never which is reviewed. A pin move to an engine no
#: review names leaves every gated completion refused until its review is recorded.
REVIEW_RECEIPT: Path = paths.REPO_ROOT / "docs" / "data" / "reviewed-producers.json"
REVIEW_RECEIPT_SCHEMA: str = "ogstores-reviewed-producers-v1"
_REVIEW_KEYS: frozenset[str] = frozenset({"rule", "engine_commit", "reviewed", "evidence", "recorded", CONFIRMED})
#: A Store's directory name ends so (`paths.store_path`).
STORE_SUFFIX: str = ".opengwasdb"
#: The engine's digest of every byte of a Store (`info --content-digest`, opengwasdb #579).
STORE_DIGEST_ALGORITHM: str = "opengwasdb-store-content-sha256-v1"
#: The digest of an input that is not a Store, as this module computes it.
INPUT_DIGEST_ALGORITHM: str = "ogstores-content-sha256-v1"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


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


#: The marker identity's flag that its publication is a corrected rebuild's (`corrects`).
CORRECTION: str = "correction"


def interrupted_correction(marker: Mapping[str, Any] | None) -> bool:
    """Whether a pending publication marker is a corrected rebuild's (ADR 0045, amendment of 17 Dec 2026).

    Its recovery is the operator's decision, for that Store only
    (`release --recover-publication`): neither the next run nor a failed
    run's settlement finishes it.
    """
    identity = marker.get("identity") if isinstance(marker, Mapping) else None
    return isinstance(identity, Mapping) and identity.get(CORRECTION) is True


def corrects(bundle: Bundle) -> bool:
    """Whether the bundle is a corrected rebuild: one that declares a `release_revision` (ADR 0045, 17 Dec 2026).

    Its publication binds the engine's digest of every byte to the marker
    (`register.verify_publishable`), and an interrupted one waits for an
    operator's Store-scoped recovery (`interrupted_correction`).
    """
    return revision(bundle) is not None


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
    resumed = argv[1:2] and argv[1] in RESUMED_COMPLETIONS.values()
    ran = release_id_args(record.get("planned_argv") or [] if resumed else argv)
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
    """Refuse to publish a staged Store that is not the one its marker verified (#627).

    The identity and fingerprint are read again; when the marker also binds
    the Store's content digest (a gated completion), so is that, since the
    fingerprint does not see a same-size change to a plane's bytes.
    """
    if not isinstance(marker_identity, Mapping) or not marker_identity.get("release_id"):
        raise ReleaseIdentityError(
            f"the publication marker records no verified identity for {candidate}, so what it would publish "
            "cannot be checked"
        )
    now = staged_identity(candidate, runner=runner)
    if "content_digest" in marker_identity:
        now["content_digest"] = store_digest(candidate, runner=runner)
    verified = {key: value for key, value in marker_identity.items() if key != CORRECTION}
    if now != verified:
        raise ReleaseIdentityError(
            f"{candidate} is not the Store the marker verified: it reports {now['release_id']} "
            f"(fingerprint {now['fingerprint'].get('sha256')}, content {(now.get('content_digest') or {}).get('sha256')}), "
            f"the marker {marker_identity.get('release_id')} "
            f"(fingerprint {(marker_identity.get('fingerprint') or {}).get('sha256')}, "
            f"content {(marker_identity.get('content_digest') or {}).get('sha256')})"
        )


# -- a staged Store held read-only between review and rename ------------------------------

#: The marker key naming a Store a route sealed (`seal`): recovery gives its files back their owner's write bit.
SEALED: str = "sealed"
_WRITE_BITS = 0o222


@dataclass(frozen=True)
class Seal:
    """A staged Store made read-only, and every entry's inode, size, mode and change time once it was.

    A route that has just digested a staged Store under its run lock need not
    digest it again before the rename (#619 review: 193 GB read twice). The
    seal makes every regular file read-only first, then records each entry's
    `st_ctime_ns`, which the kernel moves on every write, truncation, chmod,
    link or rename of the entry and of any directory's contents, and which no
    unprivileged process can set back. An unchanged seal therefore shows that
    nothing in the tree changed since it was taken. The top directory's own
    change time is left out: renaming the staged Store into place moves it.
    """

    entries: Mapping[str, tuple[int, int, int, int]]
    #: The write bits the seal took from each regular file, by path relative to the Store. A file that was
    #: already read-only is not here, so giving the bits back (`unseal`) leaves it read-only (#619 review 2).
    taken: Mapping[str, int] = field(default_factory=dict)

    def marker_spec(self) -> dict[str, Any]:
        """`taken`, compact enough for a publication marker: the commonest bits, and the files that differ.

        Every regular file of the sealed tree is either given `write_bits` back
        or listed in `except` with its own (0 for one already read-only).
        """
        regular = [name for name, entry in self.entries.items() if stat.S_ISREG(entry[2])]
        bits = Counter(self.taken.get(name, 0) for name in regular)
        common = bits.most_common(1)[0][0] if bits else 0
        return {"write_bits": common,
                "except": {name: self.taken.get(name, 0) for name in regular if self.taken.get(name, 0) != common}}

    def differences(self, store: Path | str) -> list[str]:
        """The entries of `store` that are not as sealed: added, removed or changed. Empty when none."""
        now = _seal_entries(Path(store))
        changed = sorted(name for name in set(now) & set(self.entries) if now[name] != self.entries[name])
        added = sorted(set(now) - set(self.entries))
        removed = sorted(set(self.entries) - set(now))
        return ([f"changed {changed[:5]}"] if changed else []) + ([f"added {added[:5]}"] if added else []) + (
            [f"removed {removed[:5]}"] if removed else [])


def _seal_entries(store: Path) -> dict[str, tuple[int, int, int, int]]:
    entries: dict[str, tuple[int, int, int, int]] = {}
    for directory, dirs, files in os.walk(store):
        for name in (*dirs, *files):
            path = Path(directory) / name
            st = path.lstat()
            entries[str(path.relative_to(store))] = (st.st_ino, st.st_size, st.st_mode, st.st_ctime_ns)
    return entries


def seal(store: Path | str) -> Seal:
    """Make every regular file of `store` read-only and record the tree (`Seal`). Writes nothing else."""
    store = Path(store)
    taken: dict[str, int] = {}
    try:
        for directory, _dirs, files in os.walk(store):
            for name in files:
                path = Path(directory) / name
                st = path.lstat()
                if stat.S_ISREG(st.st_mode) and st.st_mode & _WRITE_BITS:
                    os.chmod(path, st.st_mode & ~_WRITE_BITS)
                    taken[str(path.relative_to(store))] = st.st_mode & _WRITE_BITS
        return Seal(_seal_entries(store), taken)
    except BaseException:
        unseal(store, Seal({}, taken))  # a seal that fails part way gives back what it took
        raise


def is_marker_spec(value: Any) -> bool:
    """Whether `value` is a `Seal.marker_spec()`."""
    return (isinstance(value, Mapping) and set(value) == {"write_bits", "except"}
            and isinstance(value["write_bits"], int) and isinstance(value["except"], Mapping)
            and all(isinstance(k, str) and isinstance(v, int) for k, v in value["except"].items()))


def unseal(store: Path | str, sealed: Seal | Mapping[str, Any]) -> None:
    """Give each file of `store` back the write bits its seal took, and no others. Idempotent.

    `sealed` is this run's `Seal`, or the `marker_spec()` a publication marker
    recorded, for a recovery that has no `Seal`: there the tree is the one the
    marker verified, so each of its regular files gets the recorded bits.
    """
    store = Path(store)
    if isinstance(sealed, Seal):
        given = dict(sealed.taken)
    elif is_marker_spec(sealed):
        exceptions, common = sealed["except"], sealed["write_bits"]
        given = {}
        for directory, _dirs, files in os.walk(store):
            for name in files:
                rel = str((Path(directory) / name).relative_to(store))
                given[rel] = int(exceptions.get(rel, common))
    else:
        raise ValueError(f"not a seal: {sealed!r}")
    for rel, bits in given.items():
        path = store / rel
        try:
            st = path.lstat()
        except FileNotFoundError:
            continue
        if bits and stat.S_ISREG(st.st_mode) and (st.st_mode & bits) != bits:
            os.chmod(path, st.st_mode | (bits & _WRITE_BITS))


def verify_sealed(marker_identity: Any, candidate: Path, sealed: Seal, *, runner: Runner | None = None) -> None:
    """`verify_staged` for a Store this run sealed and digested: the identity again, the seal for the bytes.

    The engine's fingerprint is read again, which is cheap. The content digest
    the review bound is not recomputed: the seal shows no entry changed since
    before that digest was taken. A changed seal refuses. Recovery by an
    operator has no seal, and reads the digest again (`verify_staged`).
    """
    if not isinstance(marker_identity, Mapping) or not marker_identity.get("release_id"):
        raise ReleaseIdentityError(
            f"the publication marker records no verified identity for {candidate}, so what it would publish "
            "cannot be checked"
        )
    changed = sealed.differences(candidate)
    if changed:
        raise ReleaseIdentityError(
            f"{candidate} changed after it was sealed and digested: {'; '.join(changed)}. It is not the Store the "
            "marker verified"
        )
    now = staged_identity(candidate, runner=runner)
    verified = {key: marker_identity[key] for key in ("release_id", "fingerprint") if key in marker_identity}
    if now != verified:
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
    live: bool = False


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


def served(
    bundle: Bundle, artifact_root: Path | str, *, runner: Runner | None = None,
    live: Mapping[str, Any] | None = None,
) -> list[Served]:
    """Every `release_id` the Store served: its registered record's, the live Store's, then each archive's.

    The live Store at its canonical path names its own id as `info` reports
    it, whatever the registry's record says or lacks: a record that is
    missing, or only a candidate's, does not free the id being served. An
    archive names its Validation Record's ids, and its Store's own. A Store
    that cannot report its id, and an archive without a readable record,
    refuse: an unknown history is never read as an empty one. A route that
    has already identified the live Store with its own engine passes that
    `info` answer as `live`, and it is used instead of reading the Store again.
    """
    found: list[Served] = []
    registered = bundle.root / "validation.yaml"
    _read_record(registered)
    if registered_release_id(bundle) is not None:
        found.extend(Served(r, registered, False) for r in record_release_ids(bundle, bundle.validation))
    live_p = paths.store_path(bundle.store_id, root=artifact_root)
    if live is not None or os.path.lexists(live_p):
        answer = live if live is not None else _info(live_p, runner, what="the live Store's identity")
        reported = answer.get("release_id")
        if not isinstance(reported, str) or not reported:
            raise ReleaseIdentityError(
                f"`opengwasdb info` reports no release_id for the live Store {live_p}, so the id it serves is "
                "unknown. Nothing was replaced or published."
            )
        found.append(Served(reported, live_p, False, live=True))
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


def serving_history(
    bundle: Bundle, artifact_root: Path | str, *, runner: Runner | None = None,
) -> list[Served]:
    """What the serving deployment served for the Store, when `artifact_root` is a staged one (#567).

    A staged operation (`paths.serving_roots`) is held to the serving
    deployment's history too, read only: its registered record, live Store
    and archives (`served`), so a staged release cannot claim an id serving
    has already served. Not staging, there is nothing else to read. A
    serving deployment whose history cannot be read refuses.
    """
    try:
        serving = paths.serving_roots()
    except (paths.StageIsolationError, OSError) as exc:
        raise ReleaseIdentityError(
            f"the serving deployment's history of {bundle.store_id} cannot be read ({exc}), so which "
            "release_ids it served is unknown. Nothing was replaced or published."
        ) from exc
    if serving is None:
        return []
    artifact, registry = serving
    if Path(artifact_root).resolve() == artifact:
        return []
    record = _read_record(registry / bundle.store_id / "validation.yaml")
    return served(replace(bundle, root=registry / bundle.store_id, validation=record), artifact, runner=runner)


def next_revision(bundle: Bundle, claimed: Iterable[Served]) -> int:
    """The smallest revision above every one the Store has served or declares."""
    used = [revision(bundle) or 1]
    for entry in claimed:
        match = _REVISION.match(entry.release_id)
        if match and match.group("store") == bundle.store_id:
            used.append(int(match.group("n")))
    return max(used) + 1


def require_unclaimed(
    bundle: Bundle, artifact_root: Path | str, candidate_id: str, *, runner: Runner | None = None,
    live: Mapping[str, Any] | None = None, serving_only: bool = False,
) -> None:
    """Refuse to publish a Store as `candidate_id` when the Store has served that `release_id`.

    Its history is what this deployment served (`served`) and, for a staged
    operation, what the serving deployment served (`serving_history`). A
    staged recovery passes `serving_only`: its own deployment's history was
    checked before its marker was written, and the Store it is publishing may
    already be renamed into place there, but serving may have moved since.
    """
    history = [*([] if serving_only else served(bundle, artifact_root, runner=runner, live=live)),
               *serving_history(bundle, artifact_root, runner=runner)]
    claims = [entry for entry in history if entry.release_id == candidate_id]
    if not claims:
        return
    def named(entry: Served) -> str:
        if entry.archived:
            return f"archived in {entry.evidence}"
        return f"live at {entry.evidence}" if entry.live else f"registered in {entry.evidence}"

    where = "; ".join(named(e) for e in claims)
    raise ReleaseIdentityError(
        f"Cannot publish {bundle.store_id} as release {candidate_id}: the Store has already served it "
        f"({where}). A served release_id names one content for good (ADR 0045, amendment of 17 Dec 2026). "
        f"Nothing was replaced or published. If this rebuild is approved, declare `{REVISION_KEY}: "
        f"{next_revision(bundle, history)}` in {bundle.root / 'build.yaml'} so its Stores take fresh "
        "release_ids."
    )


# -- producer evidence -------------------------------------------------------------------


def _stated(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def reviewed_producers() -> dict[str, frozenset[str]]:
    """The exact engine commits the review receipt names, by the rule each was reviewed as applying.

    The receipt is read whole and strictly: one that is missing, is not the
    schema's JSON, or holds an entry with another key set, an empty
    statement, no item of evidence or a commit that is not a full hash,
    names no engine at all; a commit spelled otherwise than an engine
    reports its own never matches one. Each item of evidence says where the review
    can be read (a public record, such as the issue comment holding its
    disposition).
    """
    def unreadable(why: str) -> ReleaseIdentityError:
        return ReleaseIdentityError(f"the review receipt {REVIEW_RECEIPT} {why}, so it names no reviewed engine")

    try:
        document = json.loads(REVIEW_RECEIPT.read_text(encoding="utf-8"))
    except OSError as exc:
        raise unreadable(f"cannot be read ({exc.strerror})") from exc
    except ValueError as exc:
        raise unreadable("is not JSON") from exc
    if not (isinstance(document, dict) and set(document) == {"schema", "reviews"}
            and document["schema"] == REVIEW_RECEIPT_SCHEMA):
        raise unreadable(f"is not a {REVIEW_RECEIPT_SCHEMA} document")
    reviews = document["reviews"]
    if not (isinstance(reviews, list) and reviews):
        raise unreadable("lists no review")
    reviewed: dict[str, set[str]] = {}
    for index, review in enumerate(reviews):
        problem = confirmation_problem(review.get(CONFIRMED)) if isinstance(review, dict) else None
        if problem:
            raise unreadable(f"has a review {index} that {problem}; a review not confirmed by the owner names "
                             "no engine")
        if not (isinstance(review, dict) and set(review) == _REVIEW_KEYS
                and all(_stated(review[key]) for key in _REVIEW_KEYS - {"evidence", CONFIRMED})
                and isinstance(review["evidence"], list) and review["evidence"]
                and all(_stated(item) for item in review["evidence"])
                and engine.is_exact_commit_hash(review["engine_commit"])):
            raise unreadable(f"has a review {index} that does not state exactly {sorted(_REVIEW_KEYS)}, "
                             "with a full engine commit and at least one item of evidence")
        reviewed.setdefault(review["rule"], set()).add(review["engine_commit"])
    return {rule: frozenset(commits) for rule, commits in reviewed.items()}


def require_reviewed_producer(rule: str, commit: Any, *, use: str) -> None:
    """Refuse to `use` an engine that is not an exact commit the review receipt names as applying `rule`."""
    try:
        reviewed = reviewed_producers()
    except ReleaseIdentityError as exc:
        raise ReleaseIdentityError(
            f"Cannot {use}: {exc}. Nothing was started, reused, deleted or published; any output is kept as it is."
        ) from exc
    if not (isinstance(commit, str) and engine.is_exact_commit_hash(commit) and commit in reviewed.get(rule, ())):
        raise ReleaseIdentityError(
            f"Cannot {use}: it must apply {rule}, and opengwasdb {commit} is not an engine reviewed as "
            f"applying it ({REVIEW_RECEIPT}). Nothing was started, reused, deleted or "
            "published; any output is kept as it is."
        )


def bind_evidence(steps: Sequence[Any]) -> list[Any]:
    """The planned steps, with each step of a gated completion's sequence bound to its rule.

    In a phase whose Store-producing step runs a command `INTENDED_RULES`
    gates, that step and every later step of the phase carry
    `evidence_rule`: the release workflow then records the producer's
    evidence and each later step's received and resulting content
    (`run.execute_step`), and acceptance requires them
    (`require_sequence_evidence`). Every other step is returned unchanged.
    """
    rules: dict[str, str] = {}
    bound = []
    for step in steps:
        if step.phase not in rules and step.name in STORE_PRODUCING_STEPS and len(step.argv) > 1:
            if step.argv[1] in INTENDED_RULES:
                rules[step.phase] = INTENDED_RULES[step.argv[1]]
        rule = rules.get(step.phase)
        bound.append(replace(step, evidence_rule=rule) if rule is not None else step)
    return bound


def store_digest(store: Path | str, *, runner: Runner | None = None) -> dict[str, str]:
    """The engine's digest of every byte of `store`, in its contract's form, or a refusal naming why."""
    try:
        digest = store_info(Path(store), runner, content_digest=True).get("content_digest")
    except (OSError, ValueError) as exc:
        raise ReleaseIdentityError(
            f"`opengwasdb info {CONTENT_DIGEST_FLAG}` gives no content digest for {store} ({exc}). An engine "
            "that offers it is needed (opengwasdb #579, paired with #627)."
        ) from exc
    if not (
        isinstance(digest, Mapping) and set(digest) == {"algorithm", "sha256"}
        and digest["algorithm"] == STORE_DIGEST_ALGORITHM
        and isinstance(digest["sha256"], str) and _SHA256.match(digest["sha256"])
    ):
        raise ReleaseIdentityError(
            f"`opengwasdb info {CONTENT_DIGEST_FLAG}` gives {digest!r} for {store}, not a content digest "
            f"of the form {{algorithm: {STORE_DIGEST_ALGORITHM}, sha256: <64 lower-case hex>}}"
        )
    return dict(digest)


def content_digest(path: Path) -> str:
    """`INPUT_DIGEST_ALGORITHM` of an input that is not a Store: a file's bytes, or every file under a directory.

    A directory's digest frames each file's relative path and its sha256 as a
    JSON pair, in path order. A symbolic link, an entry that is neither a
    regular file nor a directory, and anything that cannot be listed or read
    refuse: an input is never named by part of its content.
    """
    if path.is_symlink():
        raise ReleaseIdentityError(f"{path} is a symbolic link; an input's content is read only from its own bytes")
    if path.is_file():
        return _file_sha256(path)
    if not path.is_dir():
        raise ReleaseIdentityError(f"{path} is neither a regular file nor a directory; its content is unknown")

    def unreadable(exc: OSError) -> None:
        raise ReleaseIdentityError(f"{exc.filename} cannot be read ({exc.strerror}); the input {path} is not named")

    members = []
    for dirpath, dirnames, filenames in os.walk(path, onerror=unreadable):
        for name in [*filenames, *dirnames]:
            member = Path(dirpath, name)
            if member.is_symlink():
                raise ReleaseIdentityError(f"{member} is a symbolic link inside the input {path}")
            if member.is_file():
                members.append([member.relative_to(path).as_posix(), _file_sha256(member)])
            elif not member.is_dir():
                raise ReleaseIdentityError(f"{member} is neither a regular file nor a directory, inside the input {path}")
    return hashlib.sha256(json.dumps(sorted(members)).encode()).hexdigest()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except OSError as exc:
        raise ReleaseIdentityError(f"{path} cannot be read ({exc.strerror}); its content is not named") from exc
    return digest.hexdigest()


def input_evidence(
    inputs: Iterable[Path | str], *, strict: bool = True, runner: Runner | None = None
) -> list[dict[str, Any]]:
    """`[{path, digest}]` for each input: a Store's from the engine (`store_digest`), any other's own bytes.

    `strict=False` records an input whose content cannot be named with
    `digest: None` instead of refusing: an ungated `complete-dense` start does
    so under an engine without the digest, and its resume then compares what
    it could read.
    """
    evidence = []
    for item in inputs:
        path = Path(item)
        try:
            if path.name.endswith(STORE_SUFFIX):
                digest: Any = store_digest(path, runner=runner)
            else:
                digest = {"algorithm": INPUT_DIGEST_ALGORITHM, "sha256": content_digest(path)}
        except ReleaseIdentityError:
            if strict:
                raise
            digest = None
        evidence.append({"path": str(path), "digest": digest})
    return evidence


def require_same_inputs(
    started: Mapping[str, Any], inputs: Iterable[Path | str], *, use: str, runner: Runner | None = None,
    now: list[dict[str, Any]] | None = None,
) -> None:
    """Refuse to `use` a checkpoint unless its inputs are, as far as they were read, the content it started from.

    A start record from before #627 names no inputs and is judged by its plan
    and engine alone, as it was. Otherwise each input is read now as it was
    at the start (`input_evidence(strict=False)`), and any difference, an
    input no longer read included, refuses; the checkpoint is kept. A caller
    that has just read them all (`now`) passes that reading instead.
    """
    recorded = started.get("inputs")
    if recorded is None and "inputs" not in started:
        return
    if now is None:
        now = input_evidence(inputs, strict=False, runner=runner)
    if now != recorded:
        changed = [e["path"] for e in now if not isinstance(recorded, list) or e not in recorded]
        raise ReleaseIdentityError(
            f"Cannot {use}: its inputs are not the content it started from ({', '.join(changed) or 'its input list'}). "
            "Nothing was resumed or deleted; the checkpoint is kept."
        )


def own_inputs(step: Any, store: Path | str) -> list[Path]:
    """A later gated step's inputs other than the `store` it works on: the content it reads beside it (#627)."""
    return [Path(item) for item in step.inputs if Path(item) != Path(store)]


def later_step_evidence(
    step: Any, received: Mapping[str, str], started: list[dict[str, Any]], store: Path | str, staged: Path,
    *, runner: Runner | None = None,
) -> dict[str, Any]:
    """A later gated step's record, taken after it succeeded: what it received, its own inputs, what it left.

    `started` is the evidence of its `own_inputs` from before it ran; they
    must read the same now.
    """
    if input_evidence(own_inputs(step, store), runner=runner) != started:
        raise ReleaseIdentityError(
            f"the inputs of {step.name} changed while the step ran; its output is kept, and is not accepted"
        )
    return {"received": dict(received), "resulting": store_digest(staged, runner=runner), "inputs": started}


def producer_evidence(
    step: Any, executed_argv: Sequence[str], engine_commit: str, started: list[dict[str, Any]], staged: Path,
    *, runner: Runner | None = None, reread: bool = True,
) -> dict[str, Any]:
    """A gated Store-producing step's receipt, taken after it succeeded: rule, engine, argv, inputs, output.

    `started` is its inputs' evidence from before it ran; they must read
    the same now, or the step's output is not evidence of those inputs. A
    retry that records an output its engine had already finished
    (`run.execute_step`) has just read them as `started`, so passes
    `reread=False`.
    """
    if reread and input_evidence(step.inputs, runner=runner) != started:
        raise ReleaseIdentityError(
            f"the inputs of {step.name} changed while the step ran; its output is kept, and is not accepted"
        )
    return {
        "rule": step.evidence_rule,
        "engine_commit": engine_commit,
        "planned_argv": list(step.argv),
        "argv": list(executed_argv),
        "inputs": started,
        "output": store_digest(staged, runner=runner),
    }


def record_succeeded(record: Any) -> bool | None:
    """Whether a step record says it succeeded: True, False, or None when it does not say so plainly.

    Success is `success: true` with exit code 0, and failure `success: false`;
    anything else (`success: 1`, a missing or boolean exit code beside
    `success: true`, a record that is not a mapping) says neither, and is
    never read as either.
    """
    if not isinstance(record, Mapping) or not isinstance(record.get("success"), bool):
        return None
    if record["success"] is False:
        return False
    exit_code = record.get("exit_code")
    return True if type(exit_code) is int and exit_code == 0 else None


def require_sequence_evidence(
    steps: Sequence[Any], records: Mapping[str, Mapping[str, Any] | None], staged: Path,
    *, runner: Runner | None = None,
) -> dict[str, str] | None:
    """The digest of a staged gated completion, held to the evidence of every stage that made it.

    `steps` are a phase's planned steps (bound here); `records` their records
    by name. The producer's record names the plan's rule, an engine reviewed
    for it (the engine its record ran), the plan's argv and inputs, the
    inputs' content now, and its output; each later step received what the
    one before it left, and the last left the staged Store's bytes now.
    A later step also read its own inputs (an LD Store, a reference) at the
    content they hold now. Nothing is read from a record's command name. The
    stages up to the first without a record, or whose record says it failed,
    are checked: `register` has already required them all; a retry's
    preflight checks those it would reuse. A record that does not say plainly
    whether it succeeded (`record_succeeded`) refuses, and the producer's
    engine is named before its evidence, so a record from before the evidence
    existed is refused for the engine that wrote it. Returns the
    staged Store's digest, or None when the phase is not gated or its
    producer has not succeeded.
    """
    sequence = [step for step in bind_evidence(steps) if step.evidence_rule is not None]
    if not sequence:
        return None
    store = sequence[0].outputs[0]

    def refuse(step: Any, why: str) -> ReleaseIdentityError:
        return ReleaseIdentityError(
            f"Cannot accept the staged Store {staged}: step {step.name!r} {why}. Nothing was reused, "
            "deleted or published; the staged Store is kept."
        )

    expected: Any = None
    left_by = sequence[0].name
    for index, step in enumerate(sequence):
        record = records.get(step.name)
        if record is None:
            break
        ended = record_succeeded(record)
        if ended is None:
            raise refuse(step, f"has a record that does not say plainly whether it succeeded (success "
                               f"{record.get('success')!r}, exit code {record.get('exit_code')!r})"
                         if isinstance(record, Mapping) else "has a record that is not a mapping")
        if not ended:
            break
        if index == 0:
            # Named first: a record from before the evidence existed is refused for its engine.
            require_reviewed_producer(step.evidence_rule, record.get("opengwasdb_rev"), use=f"accept {step.name}'s output")
        evidence = record.get("evidence")
        if not isinstance(evidence, Mapping):
            raise refuse(step, "has no evidence of the content it received and left")
        if index == 0:
            if evidence.get("rule") != step.evidence_rule or evidence.get("engine_commit") != record.get("opengwasdb_rev"):
                raise refuse(step, f"names rule {evidence.get('rule')!r} by {evidence.get('engine_commit')!r}, not "
                                   f"{step.evidence_rule} by the engine its record ran")
            if evidence.get("planned_argv") != list(step.argv) or evidence.get("argv") != record.get("argv"):
                raise refuse(step, "names another argv than the plan's and the one its record ran")
            if evidence.get("inputs") != input_evidence(step.inputs, runner=runner):
                raise refuse(step, "does not name exactly the plan's inputs at their content now")
            expected = evidence.get("output")
        else:
            if evidence.get("received") != expected:
                raise refuse(step, "received other content than the step before it left; "
                                   + _manual_recovery(staged, steps))
            if evidence.get("inputs") != input_evidence(own_inputs(step, store), runner=runner):
                raise refuse(step, "does not name exactly the plan's inputs at their content now")
            expected = evidence.get("resulting")
        left_by = step.name
        if not (isinstance(expected, Mapping) and expected.get("algorithm") == STORE_DIGEST_ALGORITHM
                and isinstance(expected.get("sha256"), str) and _SHA256.match(expected["sha256"])):
            raise refuse(step, f"names no content digest of the form {STORE_DIGEST_ALGORITHM}")
    if expected is None:
        return None
    now = store_digest(staged, runner=runner)
    if now != dict(expected):
        # A post step writes the staged Store in place: one stopped part-way leaves bytes no
        # evidence describes, so nothing continues from them, and nothing restores them (#627).
        raise ReleaseIdentityError(
            f"Cannot accept the staged Store {staged}: its content now ({now['sha256']}) is not what step "
            f"{left_by!r}, its last evidenced step, left ({expected['sha256']}). A step that writes it in place "
            "was stopped part-way, or it was changed since, and no step continues from bytes nothing evidences. "
            "Nothing was reused, deleted or published; the staged Store is kept. " + _manual_recovery(staged, steps)
        )
    return now


def require_bound_not_imputed(
    b: Bundle, steps: Sequence[Any], records: Mapping[str, Any], staged: Path,
) -> None:
    """Refuse a staged gated completion whose producer read other not-imputed decisions than `b` binds now (#618).

    The bundle's table is held to its binding first (`bundle.bound_not_imputed`).
    The producer's evidence names the staged table's content as it read it;
    that digest is compared with the binding, so the staged copy is not read
    again. A regenerated declaration, its table and binding both changed,
    leaves the staged copy, and so `require_sequence_evidence`, as they were:
    only this names that the result was made from other decisions. A
    producer that has not succeeded, or has no evidence, is left to
    `require_sequence_evidence`.
    """
    try:
        bound_not_imputed(b)
        bound = not_imputed_binding(b.build)
    except ValueError as exc:
        raise ReleaseIdentityError(f"Cannot accept the staged Store {staged}: {exc}") from exc
    if bound is None:
        # No declared table: a recipe's own file at that path, or none, is any input,
        # held by `require_sequence_evidence` to the plan's argv and its content.
        return
    sequence = [step for step in bind_evidence(steps) if step.evidence_rule is not None]
    if not sequence:
        return
    record = records.get(sequence[0].name)
    evidence = record.get("evidence") if record_succeeded(record) is True else None
    inputs = evidence.get("inputs") if isinstance(evidence, Mapping) else None
    if not isinstance(inputs, list):
        return
    table = str(paths.not_imputed_path(b.store_id, root=staged.parent.parent))
    read = next((item.get("digest") for item in inputs if isinstance(item, Mapping) and item.get("path") == table), None)
    used = read.get("sha256") if isinstance(read, Mapping) else None
    if used != bound:
        raise ReleaseIdentityError(
            f"Cannot accept the staged Store {staged}: step {sequence[0].name!r} read the not-imputed table "
            f"{NOT_IMPUTED_SIDECAR} with sha256 {used or '(none)'}, but build.yaml binds {bound}. "
            "The release's decisions changed since it was made. Nothing was reused, deleted or published; the "
            "staged Store is kept. " + _manual_recovery(staged, steps)
        )


def require_producer_receipt_kept(
    steps: Sequence[Any], records: Mapping[str, Any], rewritten: Collection[str], staged: Path, *, start_left: bool,
) -> None:
    """Refuse a run that would rewrite the only receipt of a staged gated completion's producer (#627 review).

    `steps` are a phase's planned steps, `records` their records as they
    are on disk, `rewritten` the names of those the run will write again
    and `start_left` whether the completion's start record is still there.
    Snakemake removes a job's output before the job runs, so a producer
    (`complete`) scheduled again, by an input's mtime or an incomplete mark,
    loses the success record that binds the staged Store to the reviewed
    producer and its inputs. While the start record is left, it holds that
    evidence, and the retry continues from it (`run.execute_step`); once
    the first post step has removed it, the record is the only one, and
    `complete` cannot be made again over the staged Store it describes.
    That run is refused before any job, with the Store's manual route;
    nothing is moved or deleted.
    """
    sequence = [step for step in bind_evidence(steps) if step.evidence_rule is not None]
    if not sequence or start_left or sequence[0].name not in rewritten:
        return
    producer = sequence[0]
    if record_succeeded(records.get(producer.name)) is not True:
        return
    store_id, root = staged.parent.name, staged.parent.parent
    raise ReleaseIdentityError(
        f"Cannot run step {producer.name!r} of {store_id} again over the staged Store {staged}: Snakemake would "
        f"remove its record {paths.record_path(store_id, producer.name, root=root)} before the step runs, and that "
        "record is the only evidence left of what made the staged Store (the completion's start record is gone). "
        "This run schedules it again because an input is newer than the record, or the record is marked "
        "incomplete. Nothing was run, moved or deleted; the staged Store and its records are kept. "
        + _manual_recovery(staged, steps)
    )


def _manual_recovery(staged: Path, steps: Sequence[Any]) -> str:
    """The manual route out of a staged gated completion no evidence describes (#627; ADR 0045, amendment of 17 Dec 2026).

    `staged` is the release's staged Store (`paths.partial_store_path`, as
    both callers give it) and `steps` its completion phase's planned steps.
    Every record of that phase still on disk is named, with the completion's
    start record when one is left, so that none is reused once the Store it
    describes is gone: a Rho record left in place, say, would let the next
    run skip Rho and clump a Store that is not there. Moved aside, they are
    kept as the evidence of what was there. The build phase's records and
    the inputs stay, so the completion is made again from the same plan,
    inputs and release id. Nothing here moves or restores anything.
    """
    store_id, root = staged.parent.name, staged.parent.parent
    phase = [paths.record_path(store_id, step.name, root=root) for step in steps]
    left = [path for path in [*phase, paths.completion_start_path(store_id, root=root)] if os.path.lexists(path)]
    return (
        "Recovery is manual (ADR 0045, amendment of 17 Dec 2026): its operator moves the staged Store aside, "
        f"kept, and with it, kept, every record left of this completion phase: {', '.join(map(str, left))}. "
        "The build phase's records and the inputs stay as they are, so the next run makes the completion again "
        "from its plan and the same inputs, under the same release id."
    )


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


@contextmanager
def read_pinned(bundle: Bundle, pinned: str, artifact_root: Path | str, *, runner: Runner | None = None) -> Iterator[Path]:
    """The Store a pinned `(store_id, release_id)` names, held still until the block ends (#627).

    The only way this package hands out a Store for a pin: the path is valid
    for the block and no longer. Throughout, the Store's own release lock is
    held shared (`release.held_shared`), so no run, publication, Increment,
    rewrite or recovery of that Store, each of which takes it exclusively,
    can move it; one already holding it refuses the read, which never waits.
    No other Store and no other lock is held, so the lock order (an
    Increment's private lock before the release lock) is untouched. A
    publication pending under its marker, or a replaced Store waiting as
    `.backup`, refuses too: a publication may be part-way. (A Snakemake
    register job holds the lock as it publishes, `release.held_for_registration`.) When the block ends, the Store must
    still be the directory resolved, with no publication pending; otherwise
    what was read may be another release's, and is refused. Nothing is
    written but the lock file, created if missing as a run creates it.
    """
    from ogstores import release  # the lock's owner imports this module

    store_id = bundle.store_id
    try:
        with release.held_shared(store_id, artifact_root):
            _require_no_publication(store_id, artifact_root, pinned)
            store = _resolve(bundle, pinned, artifact_root, runner=runner)
            before = os.stat(store)
            yield store
            try:
                after = os.stat(store)
            except OSError:
                after = None
            if after is None or (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
                raise ReleaseIdentityError(
                    f"{store_id} release {pinned} moved while it was read: {store} is no longer the Store "
                    "resolved for the pin, so what was read may be another release's. Discard it and read again."
                )
            _require_no_publication(store_id, artifact_root, pinned)
    except release.ReleaseInProgressError as exc:
        raise ReleaseIdentityError(
            f"{store_id} release {pinned} cannot be read now: {exc}, so the release may be moving. "
            "Nothing was read; read it again once that run has finished."
        ) from None
    except OSError as exc:
        raise ReleaseIdentityError(
            f"{store_id} release {pinned} cannot be held still ({exc}), so it is not read."
        ) from exc


def _require_no_publication(store_id: str, artifact_root: Path | str, pinned: str) -> None:
    for leftover in (paths.publication_marker(store_id, root=artifact_root),
                     paths.backup_store_path(store_id, root=artifact_root)):
        if os.path.lexists(leftover):
            raise ReleaseIdentityError(
                f"{store_id} release {pinned} is not read: a publication of {store_id} is pending ({leftover}), "
                "so which release its paths hold is not settled. Nothing was read."
            )


def _resolve(bundle: Bundle, pinned: str, artifact_root: Path | str, *, runner: Runner | None = None) -> Path:
    """The Store a pinned `(store_id, release_id)` names: the live one, or an archived one; only under `read_pinned`.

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
    "SEALED",
    "Seal",
    "seal",
    "unseal",
    "is_marker_spec",
    "verify_sealed",
    "INPUT_DIGEST_ALGORITHM",
    "INTENDED_RULES",
    "REFERENCE_N_RULE",
    "REVIEW_RECEIPT",
    "REVISION_KEY",
    "STORE_DIGEST_ALGORITHM",
    "ReleaseIdentityError",
    "Served",
    "bind_evidence",
    "CORRECTION",
    "content_digest",
    "corrects",
    "interrupted_correction",
    "identity_of",
    "input_evidence",
    "next_revision",
    "phase_release_id",
    "producer_evidence",
    "record_succeeded",
    "release_id",
    "release_id_args",
    "require_reviewed_producer",
    "reviewed_producers",
    "require_same_inputs",
    "require_producer_receipt_kept",
    "require_sequence_evidence",
    "require_unclaimed",
    "read_pinned",
    "revision",
    "served",
    "serving_history",
    "staged_identity",
    "store_digest",
    "verify_candidate",
    "verify_staged",
]
