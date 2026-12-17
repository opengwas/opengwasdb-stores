"""Release identity: the `release_id` a release's Store takes, and the ones it may not claim (#627).

A Store id names a sequence of Store Releases, each with its own `release_id`
(ADR 0004, as ADR 0045 amends it). A served `release_id` names one content for
good: the ruling on #625 (ADR 0045, amendment of 17 Dec 2026) keeps the Store
and Analysis IDs through a correction or a corrected rebuild, and gives the
changed data a fresh `release_id`. This module is the one owner of both halves:

- **Allocation.** `release_id` is what `plan` passes as `--release-id`: the
  Store id for a release's first (Observed-Only, or two-id child) Store, that
  with `-completed` for the Store a release completes itself (ADR 0037). A
  Build Recipe that rebuilds a served release declares `release_revision: N`
  (N >= 2), approved with the bundle like every other recipe change; its
  Stores are then `<store-id>-rN` and `<store-id>-rN-completed`. A recipe
  without the key keeps the identities it always had, so every existing
  record, checkpoint and pin still matches its plan.
- **Collision.** `served` lists the `release_id`s a Store has served, from its
  registered Validation Record and from each archived one under
  `replaced/<UTC>/`. `require_unclaimed` refuses a staged Store whose
  `release_id` is among them, before anything is replaced, unless the engine's
  content fingerprint shows it is the live release's content unchanged.
- **Producers.** `SUPERSEDED_PRODUCERS` names the exact engine commits whose
  Store-producing output is known to apply a superseded rule.
  `require_reusable_producer` refuses to reuse, register or resume such
  output, and output whose record names no exact producer.
- **Lookup.** `resolve` finds the Store a pinned `(store_id, release_id)`
  names, live or archived, and refuses rather than return another release.

Nothing here opens a Store: the engine's `info` is the only reader (ADR 0023).
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ogstores import engine, paths
from ogstores.bundle import VALIDATED_RECORD_STATUSES, Bundle
from ogstores.store_info import Runner, run_engine_json

#: The Build Recipe key that gives a rebuild fresh release identities.
REVISION_KEY: str = "release_revision"
#: The suffix of the release a release that completes its own Store publishes second (ADR 0037).
COMPLETED_RELEASE_SUFFIX: str = "-completed"
_REVISION = re.compile(r"^(?P<store>OGS-\d{5})-r(?P<n>[0-9]+)(?:" + re.escape(COMPLETED_RELEASE_SUFFIX) + ")?$")

#: Engine commits whose Store-producing output applies a rule a later ruling
#: superseded, each with the rule and the ruling. Output one of them wrote is
#: never reused, registered or resumed; a rebuild runs the pinned engine.
SUPERSEDED_PRODUCERS: Mapping[str, str] = {
    "45ea0397bbd368a30028227814b4e93f19693c8b": (
        "its completions take each Analysis's sample_size as the reference N, the rule "
        "opengwasdb ADR 0116 decision 2 stated before its 14 Dec 2026 amendment "
        "(opengwas/opengwasdb#587); OGS-00011's unregistered completion is one "
        "(opengwas/opengwasdb#579, stores#627)"
    ),
}


class ReleaseIdentityError(ValueError):
    """A release would claim a served identity, a producer cannot be reused, or a pinned release does not resolve."""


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


@dataclass(frozen=True)
class Served:
    """A `release_id` a Store served, and the record that says so."""

    release_id: str
    evidence: Path
    archived: bool


def _record_ids(record: Mapping[str, Any], bundle: Bundle) -> list[str]:
    """The `release_id`s one validated record names: recorded, or implied for a record from before #627."""
    observed = record.get("observed") if isinstance(record.get("observed"), Mapping) else {}
    recorded = observed.get("release_id")
    ids: list[str] = []
    if isinstance(recorded, str) and recorded:
        ids.append(recorded)
    else:
        # Written before #627: the plan then always passed the first identities.
        state = observed.get("completion_state") or record.get("completion_state")
        if state == "reference_completed" and bundle.completes_own_store:
            ids.append(f"{bundle.store_id}{COMPLETED_RELEASE_SUFFIX}")
        else:
            ids.append(bundle.store_id)
    # A self-completed release's build phase was published, under its own id, first.
    if bundle.completes_own_store and ids[0].endswith(COMPLETED_RELEASE_SUFFIX):
        ids.append(ids[0][: -len(COMPLETED_RELEASE_SUFFIX)])
    for entry in record.get("increments") or []:
        if isinstance(entry, Mapping):
            ids.extend(
                str(entry[key]) for key in ("release_id", "source_release_id")
                if isinstance(entry.get(key), str) and entry[key]
            )
    return ids


def registered_release_id(bundle: Bundle) -> str | None:
    """The `release_id` the bundle's registered Validation Record served, or None when it served none."""
    record = bundle.validation
    if not isinstance(record, Mapping) or record.get("status") not in VALIDATED_RECORD_STATUSES:
        return None
    return _record_ids(record, bundle)[0]


def _read_record(path: Path) -> Mapping[str, Any] | None:
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(loaded, Mapping):
        raise ReleaseIdentityError(f"{path} is not a Validation Record mapping; its served release_ids are unknown")
    return loaded


def served(bundle: Bundle, artifact_root: Path | str) -> list[Served]:
    """Every `release_id` the Store served: its registered Validation Record's, then each archived one's.

    Only a validated record served its release. An unreadable record refuses:
    an unknown history is never read as an empty one.
    """
    found: list[Served] = []
    sources = [(bundle.root / "validation.yaml", False)]
    replaced = paths.store_dir(bundle.store_id, root=artifact_root) / paths.REPLACED_DIRNAME
    if replaced.is_dir():
        sources.extend((archive / "validation.yaml", True) for archive in sorted(replaced.iterdir()))
    for path, archived in sources:
        record = _read_record(path)
        if record is None or record.get("status") not in VALIDATED_RECORD_STATUSES:
            continue
        found.extend(Served(rid, path, archived) for rid in dict.fromkeys(_record_ids(record, bundle)))
    return found


def next_revision(bundle: Bundle, claimed: Iterable[Served]) -> int:
    """The smallest revision above every one the Store has served or declares."""
    used = [revision(bundle) or 1]
    for entry in claimed:
        match = _REVISION.match(entry.release_id)
        if match and match.group("store") == bundle.store_id:
            used.append(int(match.group("n")))
    return max(used) + 1


def _info(store: Path, runner: Runner | None) -> Mapping[str, Any]:
    return run_engine_json(["opengwasdb", "info", str(store), "--format", "json", "--fingerprint"], runner=runner)


def _same_content(candidate: Path, live: Path, rid: str, runner: Runner | None) -> bool:
    """Whether the engine reports both Stores as `rid` with one content fingerprint (ADR 0112 §9)."""
    try:
        staged, published = _info(candidate, runner), _info(live, runner)
    except (OSError, ValueError):
        return False
    fingerprint = staged.get("fingerprint")
    return (
        staged.get("release_id") == rid == published.get("release_id")
        and isinstance(fingerprint, Mapping) and bool(fingerprint.get("sha256"))
        and fingerprint == published.get("fingerprint")
    )


def require_unclaimed(
    bundle: Bundle,
    phase: str,
    artifact_root: Path | str,
    *,
    candidate: Path,
    live: Path | None = None,
    runner: Runner | None = None,
) -> str:
    """Refuse to publish `candidate` under a `release_id` the Store has served, unless nothing changed.

    Called before publication replaces anything. The planned identity is
    checked against `served`; a match passes only when `live` is the release
    with that identity and the engine fingerprints both as one content. Returns
    the identity checked.
    """
    rid = phase_release_id(bundle, phase)
    claims = [entry for entry in served(bundle, artifact_root) if entry.release_id == rid]
    if not claims:
        return rid
    if live is not None and os.path.lexists(live) and _same_content(candidate, live, rid, runner):
        return rid
    where = "; ".join(
        f"{'archived' if entry.archived else 'registered'} in {entry.evidence}" for entry in claims
    )
    raise ReleaseIdentityError(
        f"Cannot publish {bundle.store_id}: its staged Store would be release {rid}, which the Store has "
        f"already served ({where}), and nothing shows it is that release's content unchanged. A served "
        "release_id names one content for good (ADR 0045, amendment of 17 Dec 2026). Nothing was replaced "
        f"or published. If this rebuild is approved, declare `{REVISION_KEY}: "
        f"{next_revision(bundle, served(bundle, artifact_root))}` in {bundle.root / 'build.yaml'} so its "
        "Stores take fresh release_ids, and run it again."
    )


def require_reusable_producer(record: Mapping[str, Any], where: Path | str, *, use: str) -> None:
    """Refuse to `use` a Store-producing step's output unless its record names an exact, current producer.

    The producer is the engine commit the step's record names: the evidence
    `register` already takes for who wrote a Store (#253). A record that names
    none cannot be verified, and one named in `SUPERSEDED_PRODUCERS` applied a
    superseded rule; either is refused. Neither the command line nor the
    format establishes compatibility, and the validator's engine plays no part.
    """
    commit = record.get("opengwasdb_rev")
    remedy = (
        "Nothing was reused. Rebuild it with the pinned engine (`--config force=1` discards the "
        "output and rebuilds it), or keep it only as a proof input under its own approval (#625)."
    )
    if not isinstance(commit, str) or not engine.is_exact_commit_hash(commit):
        raise ReleaseIdentityError(
            f"Cannot {use}: {where} names no exact engine commit ({commit!r}), so which rule produced its "
            f"output cannot be verified. {remedy}"
        )
    reason = SUPERSEDED_PRODUCERS.get(commit)
    if reason is not None:
        raise ReleaseIdentityError(
            f"Cannot {use}: {where} was written by opengwasdb {commit}, whose output applies a superseded "
            f"rule: {reason}. {remedy}"
        )


def resolve(
    store_id: str,
    pinned: str,
    artifact_root: Path | str,
    *,
    runner: Runner | None = None,
    info: Callable[[Path], Mapping[str, Any]] | None = None,
) -> Path:
    """The Store a pinned `(store_id, release_id)` names: the live one, or an archived one.

    Each candidate is identified by the engine's own `info`, never by where it
    lies. Exactly one Store must report `pinned`; none, or more than one,
    refuses, so a stale pin never reads another release's data.
    """
    paths.require_valid_store_id(store_id)
    read = info or (lambda store: run_engine_json(
        ["opengwasdb", "info", str(store), "--format", "json"], runner=runner
    ))
    candidates = [paths.store_path(store_id, root=artifact_root)]
    replaced = paths.store_dir(store_id, root=artifact_root) / paths.REPLACED_DIRNAME
    if replaced.is_dir():
        candidates.extend(archive / candidates[0].name for archive in sorted(replaced.iterdir()))
    matches: list[Path] = []
    for store in candidates:
        if not store.is_dir():
            continue
        reported = read(store)
        if reported.get("store_id") not in (None, store_id):
            raise ReleaseIdentityError(f"{store} reports store_id {reported.get('store_id')!r}, not {store_id}")
        if reported.get("release_id") == pinned:
            matches.append(store)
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
    "COMPLETED_RELEASE_SUFFIX",
    "REVISION_KEY",
    "SUPERSEDED_PRODUCERS",
    "ReleaseIdentityError",
    "Served",
    "next_revision",
    "phase_release_id",
    "registered_release_id",
    "release_id",
    "require_reusable_producer",
    "require_unclaimed",
    "resolve",
    "revision",
    "served",
]
