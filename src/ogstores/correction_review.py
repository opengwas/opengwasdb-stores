"""The physical review of a same-ID correction before it is published (#626; ADR 0045, 17 Dec 2026).

`ogstores.correction` rehearses a correction's bundle in memory. This module
checks the physical release a correction would publish, through the engine
only (ADR 0023): `opengwasdb info --format json --fingerprint --analysis-map`,
with `--content-digest` on the candidate, so the candidate's identity, its
byte digest and its Analysis map come from one guarded read (#596, #627).

The owner accepts a correction in an acceptance record (`load_acceptance`):
the registered parent being replaced, the unregistered intermediate completion
used as a proof input, each splice link from that intermediate to the
candidate (its source, Increment, Increment manifest, drop list and output),
the candidate, the proof evidence, the reason, the accepted warnings and
skips, and the Release Erratum. `review` holds the live Store, the
intermediate, every link and the candidate to that record:

- every release named is the release_id and fingerprint accepted, and the
  candidate's content digest is the one accepted;
- the intermediate completes the parent: its recorded source is the parent's
  release_id and it keeps the parent's Analysis axis by id and index;
- each link starts where the previous one ended;
- each output's map is the one expected from the link's inputs established
  independently of that output: the source's map, the drop list and the
  Increment manifest, the kept ids in source order and the Increment's after
  them (ADR 0112 §2). The map is never compared with itself or with a count
  read from the same table: a truncated copy yields a plausible partial map
  (#596's engine map review);
- each output's last lineage entry records that same link: source, Increment,
  the ids dropped and added.

`bundle_agreement` then holds the Release Bundle to the physical release by
id: every active row is a physical Analysis and every physical Analysis an
active row; the reviewed opt-outs of per-variant N are the ones the release
records, apart from an owner-accepted `UnrecordedExclusion`, returned as a
named deviation; the exclusion and quality sidecars agree. `judge_findings` accepts a
validation warning only by its exact accepted message.

It writes nothing, and reads a Store's arrays itself only where the engine
has no query for what an effect-scale review must see: a release's file
inventory (`lstat`), a Top-Hit tier's rows for chosen Analyses, the
Overflow's per-Analysis offsets and the variant positions (`read_back`).
The physical facts the engine does not report, each Analysis's `sample_size` and scope, come from
the release's own `analyses.tsv`, which the caller reads once
(`publish_correction.physical_rows`).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ogstores import bundle as bundle_module
from ogstores import record_files
from ogstores.bundle import EXCLUSIONS_SIDECAR, Bundle
from ogstores.release_identity import STORE_DIGEST_ALGORITHM
from ogstores.store_info import Runner, store_info

#: The `analyses.tsv` column that carries a reviewed opt-out of per-variant N (opengwasdb ADR 0117, #618).
SAMPLE_SIZE_EXCLUSION_COLUMN: str = "sample_size_column_exclusion_reason"
#: The acceptance record's schema name.
ACCEPTANCE_SCHEMA: str = "ogstores-correction-acceptance-v1"
_ACCEPTANCE_KEYS: frozenset[str] = frozenset({
    "schema", "store_id", "reason", "approved", "registered", "parent", "intermediate", "links", "candidate",
    "proof", "accepted_warnings", "accepted_skips", "erratum",
})
#: Optional: reviewed opt-outs of per-variant N the release does not record (`UnrecordedExclusion`).
_UNRECORDED_KEY: str = "unrecorded_exclusions"
_UNRECORDED_KEYS: frozenset[str] = frozenset({"analysis_id", "sample_size", "reason"})
_RELEASE_KEYS: frozenset[str] = frozenset({"release_id", "fingerprint"})
_LINK_KEYS: frozenset[str] = frozenset({"source", "increment", "manifest", "drops", "output", "report"})
#: Optional per link: the `splice-release --prove-only` report that completes a deferred proof.
_PROVE_ONLY_KEY: str = "prove_only"
#: What `splice-release --defer-proof` writes for the proof and validate's verdict (engine `splice.DEFERRED`).
DEFERRED: str = "deferred"
_FILE_KEYS: frozenset[str] = frozenset({"path", "sha256"})
_FINGERPRINT_KEYS: frozenset[str] = frozenset({"algorithm", "n_files", "sha256"})


class CorrectionReviewRefused(ValueError):
    """The physical release, its lineage or its bundle is not the correction the owner accepted."""


@dataclass(frozen=True)
class Release:
    """A release as `info --fingerprint` names it, and where it is read when it is not the live Store."""

    release_id: str
    fingerprint: Mapping[str, Any]
    path: Path | None = None

    def identity(self) -> dict[str, Any]:
        return {"release_id": self.release_id, "fingerprint": dict(self.fingerprint)}


@dataclass(frozen=True)
class File:
    """An input file named by the acceptance record and the sha256 of its bytes."""

    path: Path
    sha256: str

    def read_bytes(self) -> bytes:
        data = self.path.read_bytes()
        if hashlib.sha256(data).hexdigest() != self.sha256:
            raise CorrectionReviewRefused(f"{self.path} is not the file accepted (sha256 {self.sha256})")
        return data


@dataclass(frozen=True)
class Link:
    """One splice: `source` minus `drops`, plus the Increment `increment`, is `output`.

    `report` is the JSON report `opengwasdb splice-release` printed for it, which carries
    the splice proof and validate's verdict; `prove_only`, the `--prove-only` report that
    completes a proof the splice deferred (`proof_errors`).
    """

    source: Release
    increment: Release
    manifest: File
    drops: File
    output: Release
    report: File
    prove_only: File | None = None


@dataclass(frozen=True)
class UnrecordedExclusion:
    """A reviewed opt-out of per-variant N that the release holds in its data but does not record.

    The release stores no per-variant N for the Analysis and keeps the reviewed
    `sample_size`, so the decision holds in the data; only the release's
    provenance record of the opt-out is missing. The owner accepts it as a named
    deviation, and the next correction of the Store that touches the Analysis
    records it (orchestrator ruling of 24 Dec 2026 on GCST90854190, #619).
    """

    analysis_id: str
    sample_size: str
    reason: str

    def describe(self) -> str:
        return (f"{self.analysis_id}: the reviewed opt-out of per-variant N ({self.reason!r}) is not recorded in this "
                f"release; the release stores no per-variant N for it and its sample_size is {self.sample_size}, as "
                "reviewed. The next correction of the Store that touches it records it")


@dataclass(frozen=True)
class Acceptance:
    """The owner's acceptance of one correction (module docstring)."""

    path: Path
    sha256: str
    store_id: str
    reason: str
    approved: Mapping[str, Any]
    registered: Release
    parent: Release
    intermediate: Release
    links: tuple[Link, ...]
    candidate: Release
    content_digest: Mapping[str, str]
    proof: tuple[File, ...]
    accepted_warnings: tuple[str, ...]
    accepted_skips: tuple[str, ...]
    erratum: str
    unrecorded_exclusions: tuple[UnrecordedExclusion, ...] = ()

    def record(self) -> dict[str, Any]:
        """What a Validation Record keeps of the acceptance: everything it bound, by value."""
        def release(r: Release) -> dict[str, Any]:
            return {**r.identity(), **({} if r.path is None else {"path": str(r.path)})}

        def file(f: File) -> dict[str, str]:
            return {"path": str(f.path), "sha256": f.sha256}

        return {
            "acceptance": {"path": str(self.path), "sha256": self.sha256},
            "reason": self.reason,
            "approved": dict(self.approved),
            "registered": release(self.registered),
            "parent": release(self.parent),
            "intermediate": release(self.intermediate),
            "links": [
                {"source": release(link.source), "increment": release(link.increment),
                 "manifest": file(link.manifest), "drops": file(link.drops), "output": release(link.output),
                 "report": file(link.report),
                 **({} if link.prove_only is None else {_PROVE_ONLY_KEY: file(link.prove_only)})}
                for link in self.links
            ],
            "candidate": {**release(self.candidate), "content_digest": dict(self.content_digest)},
            "proof": [file(f) for f in self.proof],
            "accepted_warnings": list(self.accepted_warnings),
            "accepted_skips": list(self.accepted_skips),
            "erratum": self.erratum,
            _UNRECORDED_KEY: [
                {"analysis_id": u.analysis_id, "sample_size": u.sample_size, "reason": u.reason}
                for u in self.unrecorded_exclusions
            ],
        }


def _refuse(where: str, problem: str) -> CorrectionReviewRefused:
    return CorrectionReviewRefused(f"{where}: {problem}")


def _keys(value: Any, keys: frozenset[str], where: str, *, optional: frozenset[str] = frozenset()) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _refuse(where, f"must be a mapping, not {value!r}")
    unknown = sorted(map(str, set(value) - keys - optional))
    missing = sorted(keys - set(value))
    if unknown or missing:
        raise _refuse(where, f"unknown keys {unknown}, missing keys {missing}")
    return value


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _refuse(where, f"must be a non-empty string, not {value!r}")
    return value


def _sha256(value: Any, where: str) -> str:
    text = _text(value, where)
    if len(text) != 64 or any(c not in "0123456789abcdef" for c in text):
        raise _refuse(where, f"must be 64 lower-case hex digits, not {value!r}")
    return text


def _fingerprint(value: Any, where: str) -> dict[str, Any]:
    fp = _keys(value, _FINGERPRINT_KEYS, where)
    if not isinstance(fp["n_files"], int) or isinstance(fp["n_files"], bool) or fp["n_files"] < 1:
        raise _refuse(f"{where}.n_files", f"must be a positive file count, not {fp['n_files']!r}")
    return {"algorithm": _text(fp["algorithm"], f"{where}.algorithm"), "n_files": fp["n_files"],
            "sha256": _sha256(fp["sha256"], f"{where}.sha256")}


def _release(value: Any, where: str, *, path: str = "forbidden") -> Release:
    """`path` is 'forbidden' (the live Store's), 'required' or 'optional'."""
    optional = frozenset() if path == "forbidden" else frozenset({"path"})
    keys = _RELEASE_KEYS | (frozenset({"path"}) if path == "required" else frozenset())
    r = _keys(value, keys, where, optional=optional)
    at = Path(_text(r["path"], f"{where}.path")) if "path" in r else None
    if at is not None and not at.is_absolute():
        raise _refuse(f"{where}.path", f"must be absolute, not {at}")
    return Release(_text(r["release_id"], f"{where}.release_id"), _fingerprint(r["fingerprint"], f"{where}.fingerprint"), at)


def _file(value: Any, where: str) -> File:
    f = _keys(value, _FILE_KEYS, where)
    at = Path(_text(f["path"], f"{where}.path"))
    if not at.is_absolute():
        raise _refuse(f"{where}.path", f"must be absolute, not {at}")
    return File(at, _sha256(f["sha256"], f"{where}.sha256"))


def _strings(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise _refuse(where, f"must be a list of non-empty strings, not {value!r}")
    return tuple(value)


def load_acceptance(path: Path | str) -> Acceptance | RescaleAcceptance:
    """The acceptance record at `path`, read strictly: every key named, every value of its kind.

    Its `schema` says which producer it accepts: a completion and its splice links (`Acceptance`),
    or an effect-scale correction (`RescaleAcceptance`, RESCALE_ACCEPTANCE_SCHEMA).
    """
    path = Path(path)
    data = path.read_bytes()
    where = str(path)
    try:
        document = yaml.safe_load(data.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise _refuse(where, f"is not YAML: {exc}") from exc
    if isinstance(document, Mapping) and document.get("schema") == RESCALE_ACCEPTANCE_SCHEMA:
        return _load_rescale(path, data, document)
    doc = _keys(document, _ACCEPTANCE_KEYS, where, optional=frozenset({_UNRECORDED_KEY}))
    if doc["schema"] != ACCEPTANCE_SCHEMA:
        raise _refuse(f"{where}.schema", f"must be {ACCEPTANCE_SCHEMA!r}, not {doc['schema']!r}")
    approved = _keys(doc["approved"], frozenset({"by", "at", "where"}), f"{where}.approved")
    for key in ("by", "at", "where"):
        _text(approved[key], f"{where}.approved.{key}")
    links = doc["links"]
    if not isinstance(links, list) or not links:
        raise _refuse(f"{where}.links", "must be a non-empty list of splice links")
    parsed: list[Link] = []
    for i, item in enumerate(links):
        at = f"{where}.links[{i}]"
        link = _keys(item, _LINK_KEYS, at, optional=frozenset({_PROVE_ONLY_KEY}))
        parsed.append(Link(
            source=_release(link["source"], f"{at}.source", path="required"),
            increment=_release(link["increment"], f"{at}.increment", path="required"),
            manifest=_file(link["manifest"], f"{at}.manifest"),
            drops=_file(link["drops"], f"{at}.drops"),
            output=_release(link["output"], f"{at}.output", path="optional"),
            report=_file(link["report"], f"{at}.report"),
            prove_only=(_file(link[_PROVE_ONLY_KEY], f"{at}.{_PROVE_ONLY_KEY}")
                        if _PROVE_ONLY_KEY in link else None),
        ))
    candidate_doc = _keys(doc["candidate"], _RELEASE_KEYS | frozenset({"content_digest"}), f"{where}.candidate")
    digest = _keys(candidate_doc["content_digest"], frozenset({"algorithm", "sha256"}), f"{where}.candidate.content_digest")
    if digest["algorithm"] != STORE_DIGEST_ALGORITHM:
        raise _refuse(f"{where}.candidate.content_digest.algorithm", f"must be {STORE_DIGEST_ALGORITHM!r}")
    proof = doc["proof"]
    if not isinstance(proof, list) or not proof:
        raise _refuse(f"{where}.proof", "must list the proof evidence, each {path, sha256}")
    return Acceptance(
        path=path.resolve(),
        sha256=hashlib.sha256(data).hexdigest(),
        store_id=_text(doc["store_id"], f"{where}.store_id"),
        reason=_text(doc["reason"], f"{where}.reason"),
        approved=dict(approved),
        registered=_release(doc["registered"], f"{where}.registered"),
        parent=_release(doc["parent"], f"{where}.parent"),
        intermediate=_release(doc["intermediate"], f"{where}.intermediate", path="required"),
        links=tuple(parsed),
        candidate=_release({k: candidate_doc[k] for k in _RELEASE_KEYS}, f"{where}.candidate"),
        content_digest={"algorithm": digest["algorithm"],
                        "sha256": _sha256(digest["sha256"], f"{where}.candidate.content_digest.sha256")},
        proof=tuple(_file(f, f"{where}.proof[{i}]") for i, f in enumerate(proof)),
        accepted_warnings=_strings(doc["accepted_warnings"], f"{where}.accepted_warnings"),
        accepted_skips=_strings(doc["accepted_skips"], f"{where}.accepted_skips"),
        erratum=_text(doc["erratum"], f"{where}.erratum"),
        unrecorded_exclusions=_unrecorded(doc.get(_UNRECORDED_KEY, []), f"{where}.{_UNRECORDED_KEY}"),
    )


def _unrecorded(value: Any, where: str) -> tuple[UnrecordedExclusion, ...]:
    if not isinstance(value, list):
        raise _refuse(where, f"must be a list of {{{', '.join(sorted(_UNRECORDED_KEYS))}}}, not {value!r}")
    found: list[UnrecordedExclusion] = []
    for i, item in enumerate(value):
        entry = _keys(item, _UNRECORDED_KEYS, f"{where}[{i}]")
        size = entry["sample_size"]
        if isinstance(size, bool) or not isinstance(size, (int, str)) or not str(size).strip():
            raise _refuse(f"{where}[{i}].sample_size", f"must be the reviewed sample size, not {size!r}")
        found.append(UnrecordedExclusion(_text(entry["analysis_id"], f"{where}[{i}].analysis_id"), str(size),
                                         _text(entry["reason"], f"{where}[{i}].reason")))
    if len({u.analysis_id for u in found}) != len(found):
        raise _refuse(where, "names an Analysis twice")
    return tuple(found)


def map_ids(info: Mapping[str, Any], what: str) -> list[str]:
    """The ids of `info`'s `analysis_map`, in physical order, or a refusal naming why it is no map.

    The engine already refuses a table it cannot number; this holds its answer
    to the contract: a non-empty list whose entries are each
    `{analysis_id, analysis_index}`, the index its position, no id twice.
    """
    entries = info.get("analysis_map")
    if not isinstance(entries, list) or not entries:
        raise CorrectionReviewRefused(f"`opengwasdb info --analysis-map` gives no Analysis map for the {what}")
    ids: list[str] = []
    for position, entry in enumerate(entries):
        if (not isinstance(entry, Mapping) or set(entry) != {"analysis_id", "analysis_index"}
                or entry["analysis_index"] != position or isinstance(entry["analysis_index"], bool)
                or not isinstance(entry["analysis_id"], str) or not entry["analysis_id"]):
            raise CorrectionReviewRefused(
                f"the {what}'s Analysis map entry {position} is {entry!r}, not "
                f"{{analysis_id, analysis_index: {position}}}"
            )
        ids.append(entry["analysis_id"])
    repeated = sorted(a for a, n in Counter(ids).items() if n > 1)
    if repeated:
        raise CorrectionReviewRefused(f"the {what}'s Analysis map names {repeated} more than once")
    return ids


def manifest_ids(manifest: File) -> list[str]:
    """An Increment manifest's `analysis_id`s in `analysis_index` order: its rows, read strictly."""
    data = manifest.read_bytes()
    try:
        header, body = bundle_module.read_sidecar_text(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise CorrectionReviewRefused(f"the Increment manifest {manifest.path} is not a strict TSV: {exc}") from exc
    for column in ("analysis_id", "analysis_index"):
        if header.count(column) != 1:
            raise CorrectionReviewRefused(f"the Increment manifest {manifest.path} names {column} {header.count(column)} times")
    at_id, at_index = header.index("analysis_id"), header.index("analysis_index")
    by_index: dict[int, str] = {}
    for row in body:
        try:
            index = int(row[at_index])
        except ValueError:
            raise CorrectionReviewRefused(
                f"the Increment manifest {manifest.path} has analysis_index {row[at_index]!r}") from None
        if index in by_index or not row[at_id]:
            raise CorrectionReviewRefused(f"the Increment manifest {manifest.path} repeats index {index} or has a blank id")
        by_index[index] = row[at_id]
    if sorted(by_index) != list(range(len(by_index))) or not by_index:
        raise CorrectionReviewRefused(f"the Increment manifest {manifest.path} does not number its rows 0..n-1")
    ids = [by_index[i] for i in range(len(by_index))]
    if len(set(ids)) != len(ids):
        raise CorrectionReviewRefused(f"the Increment manifest {manifest.path} names an id twice")
    return ids


def drop_ids(drops: File) -> list[str]:
    """The ids a drop list names: comma- or line-separated, each once."""
    try:
        text = drops.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CorrectionReviewRefused(f"the drop list {drops.path} is not UTF-8: {exc}") from exc
    ids = [part.strip() for line in text.splitlines() for part in line.split(",") if part.strip()]
    if not ids or len(set(ids)) != len(ids):
        raise CorrectionReviewRefused(f"the drop list {drops.path} names no id, or an id twice")
    return ids


def expected_map(source: Sequence[str], drops: Sequence[str], added: Sequence[str]) -> list[str]:
    """The physical order a splice gives: the source's kept ids in order, then the Increment's (ADR 0112 §2).

    A drop the source does not hold, or an added id the output would also
    keep from the source, refuses: the second is a replace no drop declared.
    """
    held = set(source)
    missing = [a for a in drops if a not in held]
    if missing:
        raise CorrectionReviewRefused(f"the drop list names {missing[:10]}, which the source does not hold")
    dropped = set(drops)
    kept = [a for a in source if a not in dropped]
    collide = sorted(set(kept) & set(added))
    if collide:
        raise CorrectionReviewRefused(
            f"the Increment adds {collide[:10]}, which the source keeps: a replace is a drop and an add")
    return [*kept, *added]


def check_map(observed: Sequence[str], expected: Sequence[str], what: str) -> None:
    """Every id at its expected physical index, and nothing else; names the first differences."""
    if list(observed) == list(expected):
        return
    problems: list[str] = []
    if len(observed) != len(expected):
        problems.append(f"it holds {len(observed)} Analyses, not the {len(expected)} expected")
    missing = sorted(set(expected) - set(observed))
    extra = sorted(set(observed) - set(expected))
    if missing:
        problems.append(f"missing {missing[:10]}{' and more' if len(missing) > 10 else ''}")
    if extra:
        problems.append(f"unexpected {extra[:10]}{' and more' if len(extra) > 10 else ''}")
    moved = [(i, o, e) for i, (o, e) in enumerate(zip(observed, expected)) if o != e]
    if moved:
        problems.append("first index differences " + ", ".join(
            f"{i}: {o!r} not {e!r}" for i, o, e in moved[:5]))
    raise CorrectionReviewRefused(f"the {what}'s Analysis map is not the one expected: " + "; ".join(problems))


def _identity_errors(info: Mapping[str, Any], accepted: Release, what: str) -> list[str]:
    found: list[str] = []
    if info.get("release_id") != accepted.release_id:
        found.append(f"the {what} is release {info.get('release_id')!r}, not the accepted {accepted.release_id!r}")
    if dict(info.get("fingerprint") or {}) != dict(accepted.fingerprint):
        found.append(f"the {what}'s fingerprint is {info.get('fingerprint')!r}, not the accepted "
                     f"{dict(accepted.fingerprint)!r}")
    return found


def _lineage_errors(output: Mapping[str, Any], link: Link, drops: Sequence[str], added: Sequence[str],
                    expected: Sequence[str], what: str) -> list[str]:
    """The output's last lineage entry records this link, as the engine wrote it."""
    lineage = (output.get("provenance") or {}).get("lineage")
    if not isinstance(lineage, list) or not lineage or not isinstance(lineage[-1], Mapping):
        return [f"the {what} records no splice lineage"]
    last = lineage[-1]
    checks = {
        "source_release_id": link.source.release_id,
        "source_fingerprint": dict(link.source.fingerprint),
        "increment_release_id": link.increment.release_id,
        "increment_fingerprint": dict(link.increment.fingerprint),
        "n_analyses_after": len(expected),
    }
    found = [f"the {what}'s last lineage entry records {key} {last.get(key)!r}, not {value!r}"
             for key, value in checks.items() if last.get(key) != value]
    if sorted(last.get("dropped") or []) != sorted(drops):
        found.append(f"the {what}'s last lineage entry drops other ids than the accepted drop list")
    if list(last.get("added") or []) != list(added):
        found.append(f"the {what}'s last lineage entry adds other ids than the accepted Increment manifest")
    return found


def _report(file: File, what: str) -> Mapping[str, Any]:
    """A `splice-release` JSON report, read from its accepted bytes."""
    import json

    try:
        report = json.loads(file.read_bytes().decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise CorrectionReviewRefused(f"{what} {file.path} is not one JSON object: {exc}") from exc
    if not isinstance(report, Mapping):
        raise CorrectionReviewRefused(f"{what} {file.path} is not one JSON object")
    return report


def _binding_errors(report: Mapping[str, Any], link: Link, drops: Sequence[str], added: Sequence[str],
                    what: str) -> list[str]:
    """The report names this link's splice: its output, source, Increment, drops and additions."""
    wanted = {
        "release_id": link.output.release_id,
        "source_release_id": link.source.release_id,
        "source_fingerprint": dict(link.source.fingerprint),
        "increment_release_id": link.increment.release_id,
    }
    found = [f"{what} records {key} {report.get(key)!r}, not {value!r}"
             for key, value in wanted.items() if report.get(key) != value]
    if sorted(report.get("dropped") or []) != sorted(drops):
        found.append(f"{what} drops other ids than the accepted drop list")
    if list(report.get("added") or []) != list(added):
        found.append(f"{what} adds other ids than the accepted Increment manifest")
    return found


def _scope_errors(proof: Any, verdict: Any, kept: int, added: int, what: str) -> list[str]:
    """A full engine proof whose scope is the link's: every kept and every added Analysis, no difference.

    The engine's splice proof (ADR 0112 §8b) decodes every kept cell against the
    source's and every added cell against the Increment's, then asks the answer
    proof's questions of both. A link needs all of it: a proof over fewer
    Analyses, one that refused an id or found a difference, or a validate
    verdict with an error does not establish retained or replacement equality.
    """
    if not isinstance(proof, Mapping) or not {"kept_analyses", "added_analyses", "answer_proof"} <= set(proof):
        return [f"{what} has no full proof: {proof!r}"]
    found: list[str] = []
    if proof.get("kept_analyses") != kept:
        found.append(f"{what}'s proof covers {proof.get('kept_analyses')} kept Analyses, not the {kept} the link keeps")
    if proof.get("added_analyses") != added:
        found.append(f"{what}'s proof covers {proof.get('added_analyses')} added Analyses, not the {added} the link adds")
    if proof.get("refused_ids"):
        found.append(f"{what}'s proof refused {list(proof['refused_ids'])[:10]}")
    answer = proof.get("answer_proof") if isinstance(proof.get("answer_proof"), Mapping) else {}
    for part, counts in (("kept", answer), ("added", answer.get("added") if added else {"differences": 0})):
        differences = (counts or {}).get("differences") if isinstance(counts, Mapping) else None
        if differences != 0:
            found.append(f"{what}'s answer proof found {differences} difference(s) for the {part} Analyses")
    errors = verdict.get("errors") if isinstance(verdict, Mapping) else None
    if not isinstance(errors, list):
        found.append(f"{what} has no validate verdict: {verdict!r}")
    elif errors:
        found.append(f"{what}'s validate reports {len(errors)} error(s): {errors[:3]}")
    return found


def proof_errors(link: Link, index: int, output: Mapping[str, Any], drops: Sequence[str], added: Sequence[str],
                 kept: int) -> list[str]:
    """Why link `index` lacks a successful full engine proof bound to its inputs and output.

    The splice's own report must name this splice. Its proof stands only when
    neither the report nor the output's last lineage entry says it was deferred
    (`--defer-proof`); a deferred one needs the `--prove-only` report of the
    same release, which must name the same splice. The proof that stands must
    then cover the link's scope (`_scope_errors`).
    """
    what = f"link {index}'s splice report"
    report = _report(link.report, what)
    found = _binding_errors(report, link, drops, added, what)
    lineage = (output.get("provenance") or {}).get("lineage") or [{}]
    deferred = (report.get("proof") == DEFERRED or report.get("validate") == DEFERRED
                or (isinstance(lineage[-1], Mapping) and lineage[-1].get("proof") == DEFERRED))
    proof, verdict, scope_of = report.get("proof"), report.get("validate"), what
    if link.prove_only is not None:
        scope_of = f"link {index}'s --prove-only report"
        proved = _report(link.prove_only, scope_of)
        found += _binding_errors(proved, link, drops, added, scope_of)
        proof, verdict = proved.get("proof"), proved.get("validate")
    elif deferred:
        return [*found, f"link {index}'s proof is deferred, and no completed --prove-only report binds it"]
    return found + _scope_errors(proof, verdict, kept, len(added), scope_of)


@dataclass(frozen=True)
class Review:
    """What `review` verified: the candidate's identity and digest, and the expected physical map."""

    candidate: dict[str, Any]
    identity: dict[str, Any]
    map: list[str]
    infos: dict[str, dict[str, Any]]


def _info(path: Path, what: str, runner: Runner | None, *, digest: bool = False) -> dict[str, Any]:
    try:
        return store_info(path, runner, fingerprint=True, content_digest=digest, analysis_map=True)
    except (OSError, ValueError) as exc:
        raise CorrectionReviewRefused(f"`opengwasdb info` cannot read the {what} at {path}: {exc}") from exc


def review(acceptance: Acceptance, *, live: Path, staged: Path, runner: Runner | None = None) -> Review:
    """Hold the live Store, the intermediate, every link and the staged candidate to `acceptance`.

    Each release is read once, the candidate with its content digest, side by
    side. Raises `CorrectionReviewRefused` naming every disagreement found.
    """
    reads: dict[str, tuple[Path, bool]] = {"parent": (live, False), "intermediate": (acceptance.intermediate.path, False)}
    for i, link in enumerate(acceptance.links):
        reads[f"link {i} source"] = (link.source.path, False)
        reads[f"link {i} increment"] = (link.increment.path, False)
        if link.output.path is not None and i < len(acceptance.links) - 1:
            reads[f"link {i} output"] = (link.output.path, False)
    reads["candidate"] = (staged, True)
    # One read per release path: a link's source is often the intermediate or the last link's output.
    by_path: dict[Path, tuple[str, bool]] = {}
    for what, (path, digest) in reads.items():
        named, digested = by_path.get(path, (what, False))
        by_path[path] = (named, digested or digest)
    with ThreadPoolExecutor(max_workers=min(8, len(by_path))) as pool:
        futures = {path: pool.submit(_info, path, what, runner, digest=digest) for path, (what, digest) in by_path.items()}
        read = {path: future.result() for path, future in futures.items()}
    infos = {what: read[path] for what, (path, _digest) in reads.items()}

    found: list[str] = []
    parent, intermediate, candidate = infos["parent"], infos["intermediate"], infos["candidate"]
    found += _identity_errors(parent, acceptance.parent, "live Store")
    found += _identity_errors(intermediate, acceptance.intermediate, "intermediate")
    for what in ("live Store", "intermediate", "candidate"):
        info = {"live Store": parent, "intermediate": intermediate, "candidate": candidate}[what]
        if info.get("store_id") != acceptance.store_id:
            found.append(f"the {what} is Store {info.get('store_id')!r}, not {acceptance.store_id}")
    if (intermediate.get("provenance") or {}).get("source_release_id") != acceptance.parent.release_id:
        found.append(f"the intermediate completes {(intermediate.get('provenance') or {}).get('source_release_id')!r}, "
                     f"not the live Store {acceptance.parent.release_id!r}")
    if found:
        raise CorrectionReviewRefused("; ".join(found))
    check_map(map_ids(intermediate, "intermediate"), map_ids(parent, "live Store"), "intermediate")

    previous = acceptance.intermediate
    expected: list[str] = []
    for i, link in enumerate(acceptance.links):
        last = i == len(acceptance.links) - 1
        source = infos[f"link {i} source"]
        if link.source.identity() != previous.identity():
            found.append(f"link {i} starts from {link.source.release_id!r}, not where the last ended "
                         f"({previous.release_id!r})")
        found += _identity_errors(source, link.source, f"link {i} source")
        found += _identity_errors(infos[f"link {i} increment"], link.increment, f"link {i} Increment")
        if found:
            raise CorrectionReviewRefused("; ".join(found))
        added = manifest_ids(link.manifest)
        check_map(map_ids(infos[f"link {i} increment"], f"link {i} Increment"), added, f"link {i} Increment")
        drops = drop_ids(link.drops)
        if set(drops) != set(added):
            # ADR 0045, 17 Dec 2026: a correction replaces an Analysis under its own id. Any other
            # change of membership is an ordinary Increment's add or drop (§2), never a correction's.
            raise CorrectionReviewRefused(
                f"link {i} drops {sorted(set(drops) - set(added))[:10]} and adds {sorted(set(added) - set(drops))[:10]}: "
                "a correction replaces Analyses under their own ids only (ADR 0045, 17 Dec 2026), and a change of "
                "membership is an ordinary Increment (ADR 0045 §2)")
        source_ids = map_ids(source, f"link {i} source")
        expected = expected_map(source_ids, drops, added)
        output = candidate if last else infos.get(f"link {i} output")
        what = "candidate" if last else f"link {i} output"
        if output is None:
            raise CorrectionReviewRefused(f"link {i} names no output path to read")
        found += _identity_errors(output, link.output, what)
        found += _lineage_errors(output, link, drops, added, expected, what)
        found += proof_errors(link, i, output, drops, added, len(source_ids) - len(drops))
        if found:
            raise CorrectionReviewRefused("; ".join(found))
        check_map(map_ids(output, what), expected, what)
        previous = link.output

    if set(expected) != set(map_ids(parent, "live Store")):
        found.append("the candidate does not hold exactly the live Store's Analyses: a correction keeps public "
                     "membership (ADR 0045, 17 Dec 2026)")
    if acceptance.links[-1].output.identity() != acceptance.candidate.identity():
        found.append("the last link's output is not the accepted candidate")
    found += _identity_errors(candidate, acceptance.candidate, "candidate")
    if dict(candidate.get("content_digest") or {}) != dict(acceptance.content_digest):
        found.append(f"the candidate's content digest is {candidate.get('content_digest')!r}, not the accepted "
                     f"{dict(acceptance.content_digest)!r}")
    if candidate.get("format_version") != parent.get("format_version"):
        found.append(f"the candidate is format {candidate.get('format_version')!r}, not the live Store's "
                     f"{parent.get('format_version')!r}: a correction keeps its format")
    if candidate.get("release_id") in {parent.get("release_id"), intermediate.get("release_id")}:
        found.append("the candidate reuses the release_id of its parent or intermediate; a correction is a fresh release")
    if found:
        raise CorrectionReviewRefused("; ".join(found))
    identity = {**acceptance.candidate.identity(), "content_digest": dict(acceptance.content_digest)}
    return Review(candidate=candidate, identity=identity, map=expected, infos=infos)


def _excluded(row: Mapping[str, str]) -> bool:
    return (row.get("exclude_from_build") or "").strip().lower() in {"true", "1", "yes"}


#: The release's own `analyses.tsv` rows by Analysis id, read once (`publish_correction.physical_rows`).
PhysicalRows = Mapping[str, Mapping[str, str]]

#: Columns the bundle declares and the build copies unchanged: a difference means the bundle
#: does not describe the release.
COPIED_COLUMNS: tuple[str, ...] = ("sample_size_kind", "sample_size", "n_cases", "n_controls")

#: The column the build decides (opengwasdb ADR 0117): the generator emits `analysis_level`,
#: the engine marks `variant_level` where it stores per-variant N. The Analysis Catalog takes the
#: release's (#618), so a difference is reported, not refused.
DECIDED_COLUMN = "sample_size_scope"


@dataclass(frozen=True)
class Agreement:
    """What `bundle_agreement` found: refusals, owner-accepted deviations, and reconciled facts."""

    errors: list[str]
    deviations: list[str]
    notes: list[str]


def stores_n(candidate: Mapping[str, Any], analysis_id: str) -> bool:
    """Whether the release records per-variant N for `analysis_id`: its N column was stored or repaired into it."""
    provenance = candidate.get("provenance") or {}
    stored = ((provenance.get("sample_size") or {}).get("analyses")) or []
    flagged = ((provenance.get("sample_size_repair") or {}).get("flagged")) or []
    return any(isinstance(e, Mapping) and e.get("analysis_id") == analysis_id for e in stored) or analysis_id in flagged


def bundle_agreement(b: Bundle, candidate: Mapping[str, Any], *,
                     unrecorded: Sequence[UnrecordedExclusion] = (),
                     physical_rows: PhysicalRows | None = None) -> Agreement:
    """Why `b`'s Release Bundle does not describe the physical candidate, by Analysis id, and the deviations accepted.

    Given the release's own rows, each active bundle row's `COPIED_COLUMNS`
    must equal the release's. A `DECIDED_COLUMN` difference is a note, counted
    by value pair.

    A reviewed opt-out of per-variant N the bundle carries must be the one the
    release records, except an `UnrecordedExclusion` the owner accepted: the
    bundle row carries its reason and reviewed `sample_size`, the release
    records no opt-out and stores no per-variant N for it, and the release's
    own row keeps that `sample_size` (`physical_rows`). It is returned as a
    named deviation, never passed silently. A bundle without the opt-out
    column stands only where neither the release nor the acceptance records
    an opt-out, as a note.
    """
    found: list[str] = []
    deviations: list[str] = []
    notes: list[str] = []
    try:
        header, body = bundle_module.read_sidecar_rows(b.analyses_path)
    except (OSError, ValueError) as exc:
        return Agreement([f"{b.analyses_path}: {exc}"], [], [])
    rows = [dict(zip(header, r)) for r in body]
    active = [r["analysis_id"] for r in rows if not _excluded(r)]
    physical = map_ids(candidate, "candidate")
    repeated = sorted(a for a, n in Counter(active).items() if n > 1)
    if repeated:
        found.append(f"analyses.tsv has more than one active row for {repeated[:10]}")
    missing, extra = sorted(set(physical) - set(active)), sorted(set(active) - set(physical))
    if missing:
        found.append(f"{len(missing)} physical Analyses have no active row in analyses.tsv: {missing[:10]}")
    if extra:
        found.append(f"{len(extra)} active rows of analyses.tsv are not in the physical release: {extra[:10]}")
    recorded = ((candidate.get("provenance") or {}).get("sample_size") or {}).get("excluded")
    physical_reasons = {e.get("analysis_id"): e.get("reason") for e in recorded or [] if isinstance(e, Mapping)}
    accepted = {u.analysis_id: u for u in unrecorded}
    if SAMPLE_SIZE_EXCLUSION_COLUMN not in header:
        if physical_reasons or accepted:
            found.append(f"analyses.tsv has no {SAMPLE_SIZE_EXCLUSION_COLUMN} column, but the release records "
                         f"{len(physical_reasons)} reviewed opt-outs of per-variant N and the acceptance names "
                         f"{len(accepted)}: regenerate the bundle from its reviewed inputs "
                         "(release_policy.sample_size_column_exclusions)")
        else:
            # A bundle that predates the column (OGS-00009's): with no opt-out recorded anywhere, its absence
            # says what an empty column would. Nothing adds the column to a published bundle.
            notes.append(f"analyses.tsv predates the {SAMPLE_SIZE_EXCLUSION_COLUMN} column; neither the release nor "
                         "the acceptance records an opt-out of per-variant N, so it is read as empty")
    else:
        by_id = {r["analysis_id"]: r for r in rows if not _excluded(r)}
        bundle_reasons = {a: r[SAMPLE_SIZE_EXCLUSION_COLUMN] for a, r in by_id.items() if r.get(SAMPLE_SIZE_EXCLUSION_COLUMN)}
        for analysis_id in sorted(set(bundle_reasons) | set(physical_reasons) | set(accepted)):
            bundle_reason, physical_reason = bundle_reasons.get(analysis_id), physical_reasons.get(analysis_id)
            deviation = accepted.get(analysis_id)
            if deviation is None:
                if bundle_reason != physical_reason:
                    found.append(f"{analysis_id}'s opt-out of per-variant N is {bundle_reason!r} in analyses.tsv and "
                                 f"{physical_reason!r} in the release")
                continue
            problems = _unrecorded_problems(deviation, by_id.get(analysis_id), physical_reason, candidate,
                                            physical, physical_rows)
            if problems:
                found += [f"{analysis_id} is accepted as an unrecorded opt-out of per-variant N, but {p}"
                          for p in problems]
            else:
                deviations.append(deviation.describe())
    # The contract (`bundle.check`) holds the sidecars to analyses.tsv row by row, so with the
    # active rows equal to the physical map they describe the physical release too.
    found += [f"bundle-check: {e}" for e in bundle_module.check(b)]
    path = record_files.stored(b.root / EXCLUSIONS_SIDECAR)
    if path.is_file():
        try:
            sheader, sbody = bundle_module.read_sidecar_rows(path)
        except ValueError as exc:
            found.append(f"{EXCLUSIONS_SIDECAR}: {exc}")
        else:
            if "analysis_id" in sheader:
                clash = sorted({r[sheader.index("analysis_id")] for r in sbody} & set(physical))
                if clash:
                    found.append(f"{EXCLUSIONS_SIDECAR} excludes {len(clash)} physical Analyses: {clash[:10]}")
    if physical_rows is not None:
        found += _row_errors(rows, physical, physical_rows, notes)
    return Agreement(found, deviations, notes)


def _row_errors(rows: Sequence[Mapping[str, str]], physical: Sequence[str], physical_rows: PhysicalRows,
                notes: list[str]) -> list[str]:
    """The bundle's copied columns against the release's own rows; the decided column's differences go to `notes`."""
    found: list[str] = []
    if sorted(physical_rows) != sorted(physical):
        found.append("the release's analyses.tsv does not hold the Analyses its Analysis map names")
        return found
    by_id = {r["analysis_id"]: r for r in rows if not _excluded(r)}
    differ: dict[str, list[str]] = {}
    decided: Counter[tuple[str, str]] = Counter()
    for analysis_id in physical:
        ours, theirs = by_id.get(analysis_id), physical_rows[analysis_id]
        if ours is None:
            continue
        for column in COPIED_COLUMNS:
            if column in ours and column in theirs and (ours[column] or "") != (theirs[column] or ""):
                differ.setdefault(column, []).append(f"{analysis_id} {ours[column]!r} != {theirs[column]!r}")
        if DECIDED_COLUMN in ours and DECIDED_COLUMN in theirs and ours[DECIDED_COLUMN] != theirs[DECIDED_COLUMN]:
            decided[(ours[DECIDED_COLUMN], theirs[DECIDED_COLUMN])] += 1
    for column, cases in differ.items():
        found.append(f"{len(cases)} Analyses' {column} in analyses.tsv is not the release's: {cases[:5]}")
    for (ours, theirs), n in sorted(decided.items()):
        notes.append(f"{n} Analyses are {theirs} in the release and {ours} in analyses.tsv: the release decides "
                     f"{DECIDED_COLUMN}, and the Analysis Catalog takes the release's (#618)")
    return found


def _unrecorded_problems(deviation: UnrecordedExclusion, row: Mapping[str, str] | None, physical_reason: str | None,
                         candidate: Mapping[str, Any], physical: Sequence[str],
                         physical_rows: PhysicalRows | None) -> list[str]:
    """Why an accepted unrecorded opt-out is not the deviation the ruling allows; empty when it is."""
    problems: list[str] = []
    if row is None:
        return ["analyses.tsv has no active row for it"]
    if row.get(SAMPLE_SIZE_EXCLUSION_COLUMN) != deviation.reason:
        problems.append(f"analyses.tsv carries the reason {row.get(SAMPLE_SIZE_EXCLUSION_COLUMN)!r}, not the accepted one")
    if row.get("sample_size") != deviation.sample_size:
        problems.append(f"analyses.tsv's sample_size is {row.get('sample_size')!r}, not the reviewed {deviation.sample_size}")
    if physical_reason is not None:
        problems.append(f"the release records it ({physical_reason!r}): it is no deviation")
    if deviation.analysis_id not in physical:
        problems.append("the release does not hold it")
    elif stores_n(candidate, deviation.analysis_id):
        problems.append("the release stores per-variant N for it")
    if physical_rows is None:
        problems.append("its physical sample_size was not read")
    else:
        size = (physical_rows.get(deviation.analysis_id) or {}).get("sample_size")
        if size != deviation.sample_size:
            problems.append(f"the release's own row has sample_size {size!r}, not the reviewed {deviation.sample_size}")
    return problems


def _fingerprint_text(fingerprint: Any) -> str:
    fp = fingerprint if isinstance(fingerprint, Mapping) else {}
    return f"{fp.get('n_files')} files, fingerprint {fp.get('sha256')}"


def registered_parent(parent: Mapping[str, Any], registered: str | None,
                      accepted: Release) -> tuple[list[str], list[str]]:
    """Whether the live parent is the registered release, or descends from it in place, bound by full fingerprint.

    Returns (errors, deviations). `registered` is the release the registry's
    Validation Record names; `accepted` is the registered release as the
    acceptance record binds it, by id and full fingerprint. A record written
    before #627 states no fingerprint, so the acceptance names it, and the
    engine's own lineage must carry exactly that fingerprint for that id.

    The parent is bound when it is the registered release with the accepted
    fingerprint. It is also bound when its engine lineage, read back from the
    last entry, reaches the registered id, with the accepted fingerprint,
    through steps that keep every Analysis: nothing added or dropped, and the
    same count. Such a parent was changed after registration without a new
    record, like OGS-00011's 13 Dec repair of per-variant N. It is named as a
    deviation, with both full fingerprints and each step's tool and reason.
    Anything else refuses: an unregistered history is never read as the
    registered one.
    """
    reported = parent.get("release_id")
    if registered is None:
        return [f"the registry's Validation Record names no published release, so the live Store {reported!r} "
                "cannot be bound to it"], []
    if accepted.release_id != registered:
        return [f"the acceptance record binds registered release {accepted.release_id!r}, but the registry's "
                f"record names {registered!r}"], []
    if reported == registered:
        if dict(parent.get("fingerprint") or {}) != dict(accepted.fingerprint):
            return [f"the live Store is the registered release {registered!r}, but its fingerprint "
                    f"({_fingerprint_text(parent.get('fingerprint'))}) is not the accepted "
                    f"({_fingerprint_text(accepted.fingerprint)})"], []
        return [], []
    lineage = (parent.get("provenance") or {}).get("lineage")
    steps: list[str] = []
    current = reported
    for entry in reversed(lineage if isinstance(lineage, list) else []):
        if not isinstance(entry, Mapping):
            break
        before, after = entry.get("n_analyses_before"), entry.get("n_analyses_after")
        if entry.get("added") or entry.get("dropped") or before is None or before != after:
            return [f"the live Store {reported!r} descends from {entry.get('source_release_id')!r} through "
                    f"{entry.get('tool')!r}, which changed its Analyses, before reaching the registered "
                    f"release {registered!r}"], []
        source, fingerprint = entry.get("source_release_id"), entry.get("source_fingerprint")
        steps.append(f"{current} was made from {source} ({_fingerprint_text(fingerprint)}) by {entry.get('tool')} "
                     f"({entry.get('reason')!r}), at {entry.get('at')}")
        current = source
        if current == registered:
            if dict(fingerprint or {}) != dict(accepted.fingerprint):
                return [f"the live Store's engine lineage records the registered release {registered} with "
                        f"fingerprint ({_fingerprint_text(fingerprint)}), not the accepted "
                        f"({_fingerprint_text(accepted.fingerprint)})"], []
            return [], [f"the registry's Validation Record names {registered}, but the live Store is "
                        f"{reported} ({_fingerprint_text(parent.get('fingerprint'))}), changed in place after "
                        "registration without a new record: " + "; ".join(steps)
                        + ". The registered record states no fingerprint; the acceptance binds "
                        f"{registered}'s, which the engine's lineage carries. The archive keeps the live Store "
                        "and the record it replaces together"]
    return [f"the live Store {reported!r} is not the registered release {registered!r}, and its engine lineage "
            "does not reach it"], []


def bundle_errors(b: Bundle, candidate: Mapping[str, Any]) -> list[str]:
    """`bundle_agreement`'s refusals with no deviation accepted."""
    return bundle_agreement(b, candidate).errors


def judge_findings(findings: Sequence[Mapping[str, Any]], accepted: Sequence[str],
                   accepted_skips: Sequence[str] = ()) -> tuple[list[str], list[str]]:
    """The warnings accepted, each by its exact message once per accepted copy, and the findings that are not.

    A skipped check is accepted only by its rule (`accepted_skips`): the owner
    accepted, for instance, `completion.recorded_total` going unjudged, not any
    other check going unrun.
    """
    available = list(accepted)
    carried: list[str] = []
    refused: list[str] = []
    for item in findings:
        severity = item.get("severity")
        if severity == "skip":
            if item.get("rule") not in accepted_skips:
                refused.append(f"{item.get('rule')} (skipped): {item.get('message')}")
            continue
        if severity != "warning":
            continue
        message = str(item.get("message"))
        if message in available:
            available.remove(message)
            carried.append(message)
        else:
            refused.append(f"{item.get('rule')}: {message}")
    return carried, refused


# -- an effect-scale correction (ADR 0046 §10) -------------------------------------------------
#
# The third same-ID outcome. Its producer is `opengwasdb rescale-effects` (opengwasdb ADR 0122),
# which writes a new release beside the published one, with each named Analysis's stored SE times
# one factor and its scale columns corrected. The engine proves what it wrote (every rescaled shard
# read back, every other file held to its size and time). The registry checks, without reading a
# plane: the owner's acceptance, bound to the reviewed table the command read; the engine's own
# record against that table; the release's rows against its parent's; one lineage step that
# changes no membership; and a sample read back through the engine's query.

#: The third outcome's name. `ogstores.correction` refuses it in an Increment's declaration.
EFFECT_SCALE_CORRECTED: str = "effect_scale_corrected"
#: The `analyses.tsv` columns `effect_scale_corrected` may change, and no other: the ones
#: `opengwasdb rescale-effects` writes (engine `effect_rescale.SCALE_COLUMNS`). `sample_size` is
#: not one, and the two other outcomes still change none of them.
EFFECT_SCALE_COLUMNS: tuple[str, ...] = (
    "stored_effect_scale", "original_effect_scale", "original_sd", "original_sd_method",
    "original_sd_dispersion", "sample_size_kind", "n_cases", "n_controls",
)
#: The columns a line that records an Analysis's sample size sets beside them: the N, and in a Reference-Completed
#: release the `completion_reference_n` that was the same N (engine `effect_rescale.N_COLUMNS`, `_SIDE_KEYS`).
SAMPLE_SIZE: str = "sample_size"
N_COLUMNS: tuple[str, ...] = (SAMPLE_SIZE, "completion_reference_n")
#: What an effect means beside its scale (ADR 0047): its unit, whether it is a main effect or another kind, the
#: exposure an interaction or stratum is by with its unit, and how it was derived. A line that sets one holds all
#: five on both sides, in the order the engine appends the columns (engine `model.effect_labels.EFFECT_LABEL_COLUMNS`).
EFFECT_LABEL_COLUMNS: tuple[str, ...] = (
    "effect_unit", "effect_type", "effect_exposure", "effect_exposure_unit", "effect_derivation",
)
_SIDE_KEYS: frozenset[frozenset[str]] = frozenset(
    frozenset({*EFFECT_SCALE_COLUMNS, *n, *labels})
    for n in ((), (SAMPLE_SIZE,), N_COLUMNS) for labels in ((), EFFECT_LABEL_COLUMNS))
#: The scale of an effect left in its source's own unit, which `effect_unit` names, and the ratio scales, whose
#: case counts a table may say are not known: `unknown` in both cells (engine `effect_relabel.UNKNOWN_COUNT`).
SOURCE_UNITS: str = "source_units"
_LOG_SCALES: frozenset[str] = frozenset({"log_or", "log_hazard"})
UNKNOWN_COUNT: str = "unknown"
#: The rescale acceptance record's schema name.
RESCALE_ACCEPTANCE_SCHEMA: str = "ogstores-effect-rescale-acceptance-v1"
_RESCALE_KEYS: frozenset[str] = frozenset({
    "schema", "store_id", "reason", "approved", "registered", "parent", "candidate", "table", "erratum",
    "unsettled", "read_back",
})
#: The Analyses whose scale the review has not settled: left as they are, and each named in the erratum. An
#: empty list is stated, never assumed.
_UNSETTLED_KEY: str = "unsettled"
#: The regions the owner chose for the read-back, each `CHROM:START-END`: at least one.
_READ_BACK_KEY: str = "read_back"
_WINDOW = re.compile(r"^([^:\s]+):(\d+)-(\d+)$")
#: The engine's command, as its lineage entry and record name it (engine `effect_rescale.COMMAND`).
RESCALE_COMMAND: str = "opengwasdb rescale-effects"
#: The engine's record of every rescale a release holds, on its root manifest (engine `effect_rescale.RECORD`).
RESCALE_RECORD: str = "effect_rescale"
#: The reviewed table `rescale-effects` reads (engine `effect_rescale.TABLE_COLUMNS`).
RESCALE_TABLE_COLUMNS: tuple[str, ...] = (
    "analysis_id", "basis", "stored_effect_scale", "n_cases", "n_controls", "source", "reason",
)
#: The columns a table may add, each read on the rows whose basis or evidence needs it (engine
#: `effect_rescale.OPTIONAL_COLUMNS`): the unit a `divide_sd` source measured the trait in, or an `undo_estimate`
#: source's words that it was standardised; why a `correct_sd` Analysis's stored N, not its recorded total, is the
#: study's, and the one N typed where the release keeps none per variant; the SD an `undo_estimate` row undoes, the
#: argument from its numbers where the source has no words, and why its undone cells imply an SD far from 1; the
#: sample size a row records, its evidence and kind; the `at` of the line a second rescale follows; the SD of a
#: `known_sd` row's trait, 1 where its study standardised it, and where that is stated; and the effect labels a row sets.
SOURCE_UNIT: str = "source_unit"
STORED_N_EVIDENCE: str = "stored_n_evidence"
TYPED_N: str = "n"
SD_TO_UNDO: str = "sd_to_undo"
NUMERIC_ARGUMENT: str = "numeric_argument"
BEYOND_TOLERANCE: str = "beyond_tolerance"
SAMPLE_SIZE_EVIDENCE: str = "sample_size_evidence"
SAMPLE_SIZE_KIND: str = "sample_size_kind"
FOLLOWS: str = "follows"
TRAIT_SD: str = "trait_sd"
TRAIT_SD_EVIDENCE: str = "trait_sd_evidence"
RESCALE_OPTIONAL_COLUMNS: tuple[str, ...] = (
    SOURCE_UNIT, STORED_N_EVIDENCE, TYPED_N, SD_TO_UNDO, NUMERIC_ARGUMENT, BEYOND_TOLERANCE,
    SAMPLE_SIZE, SAMPLE_SIZE_EVIDENCE, SAMPLE_SIZE_KIND, FOLLOWS, TRAIT_SD, TRAIT_SD_EVIDENCE,
    *EFFECT_LABEL_COLUMNS,
)
RESCALE_BASES: frozenset[str] = frozenset({
    "undo_sd", "linear_0_1", "label_only", "divide_sd", "correct_sd", "undo_estimate", "known_sd", "sample_size_only",
    "labels_only",
})
#: The bases that move no cell: their factor is 1, and their line never follows another (engine `_MOVES_NO_CELL`).
_MOVES_NO_CELL: frozenset[str] = frozenset({"label_only", "sample_size_only", "labels_only"})
#: Of those, the ones that keep every scale column but the N's kind (engine `_KEEPS_SCALE`).
_KEEPS_SCALE: frozenset[str] = frozenset({"sample_size_only", "labels_only"})
_RESCALE_LINE_KEYS: frozenset[str] = frozenset({
    "analysis_id", "basis", "factor", "from", "to", "source", "reason", "opengwasdb_version", "at",
})
#: On a line whose factor or guard read the Analysis's own cells: the SD they implied, its dispersion and how
#: many cells it is a median of (engine `effect_rescale.IMPLIED_KEY`, `store.implied_sd`).
IMPLIED_SD: str = "implied_sd"
_IMPLIED_KEYS: frozenset[str] = frozenset({"sd", "dispersion", "cells"})
#: The fewest cells the engine takes an implied SD from (engine `effect_rescale.MIN_IMPLIED_CELLS`).
MIN_IMPLIED_CELLS: int = 100
#: On a `correct_sd` line: the same cells measured at the Analysis's recorded `sample_size`, and every usable cell
#: of the same windows, of any frequency, at its own N (engine `IMPLIED_AT_KEY`, `IMPLIED_ALL_KEY`). Its
#: `implied_sd` carries the stored N it used (`n`: least, median, most) and the frequency floor (`maf_min`).
IMPLIED_AT: str = "implied_sd_at_sample_size"
IMPLIED_ALL: str = "implied_sd_all_frequencies"
_STORED_N_KEYS: frozenset[str] = frozenset({"min", "median", "max"})
_CORRECT_SD_KEYS: frozenset[str] = frozenset({IMPLIED_SD, IMPLIED_AT, IMPLIED_ALL, STORED_N_EVIDENCE})
#: The SD a `correct_sd` Analysis was divided by: one a build estimated from its source's frequencies, the only
#: kind the engine corrects so (engine `effect_rescale._no_stored_n`).
CORRECT_SD_METHOD: str = "estimated_from_source_maf"
#: On a `correct_sd` line of an Analysis whose frequencies are a panel's (engine ADR 0122 decision 28): the panel
#: the release was completed on (`ld_panel_id`, `ancestry`), and `implied_sd` in each minor allele frequency band
#: with the limit each band's SD was held to (engine `PANEL_KEY`, `BANDS_KEY`, `FREQUENCY_BANDS`). Its SD was one a
#: build estimated from those frequencies (`PANEL_SD_METHOD`), and stays so.
FREQUENCY_PANEL: str = "frequency_panel"
IMPLIED_BY_FREQUENCY: str = "implied_sd_by_frequency"
_PANEL_KEYS: frozenset[str] = frozenset({"ld_panel_id", "ancestry"})
_BAND_KEYS: frozenset[str] = frozenset({"maf_min", "maf_max", "sd", "dispersion", "cells", "n"})
FREQUENCY_BANDS: tuple[tuple[float, float], ...] = ((0.1, 0.2), (0.2, 0.3), (0.3, 0.4), (0.4, 0.5))
PANEL_SD_METHOD: str = "estimated_from_reference_maf"
#: The scale columns a `correct_sd` line changes: the SD, and its dispersion (engine `_corrected_columns`).
_CORRECTED_COLUMNS: frozenset[str] = frozenset({"original_sd", "original_sd_dispersion"})
_WHOLE = re.compile(r"[1-9][0-9]*")
#: The keys a line holds beyond `_RESCALE_LINE_KEYS` and `_ANY_LINE_KEYS`, by basis; one not named here holds none
#: (engine `effect_rescale._EXTRA_KEYS`).
_EXTRA_LINE_KEYS: Mapping[str, frozenset[frozenset[str]]] = {
    "linear_0_1": frozenset({frozenset(), frozenset({IMPLIED_SD})}),
    "divide_sd": frozenset({frozenset({IMPLIED_SD, SOURCE_UNIT})}),
    "correct_sd": frozenset(_CORRECT_SD_KEYS | typed | panel for typed in (frozenset(), frozenset({TYPED_N}))
                            for panel in (frozenset(), frozenset({FREQUENCY_PANEL, IMPLIED_BY_FREQUENCY}))),
    "undo_estimate": frozenset(frozenset({IMPLIED_SD, said}) | beyond for said in (SOURCE_UNIT, NUMERIC_ARGUMENT)
                               for beyond in (frozenset(), frozenset({BEYOND_TOLERANCE}))),
    "known_sd": frozenset({frozenset({TRAIT_SD, TRAIT_SD_EVIDENCE})}),
}
#: A trait's SD as a `known_sd` row writes it, a plain positive decimal, and the one that says its study standardised
#: it (engine `known_sd.faults`, `known_sd.STANDARDISED`).
_SD_DECIMAL = re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?")
STANDARDISED_SD: str = "1"
#: The keys any line may hold beside its basis's: the evidence for the sample size it records, and the line it
#: follows (engine `effect_rescale._ANY_LINE_KEYS`).
_ANY_LINE_KEYS: frozenset[str] = frozenset({SAMPLE_SIZE_EVIDENCE, FOLLOWS})
#: The methods by which a build estimated the SD it divided by, which `undo_estimate` undoes (engine `_ESTIMATED`):
#: never `source_provided`, a study's own SD. The method it leaves is a source's that was per SD already.
ESTIMATED_SD_METHODS: frozenset[str] = frozenset({
    CORRECT_SD_METHOD, PANEL_SD_METHOD, "estimated_from_beta_distribution"})
DECLARED_STANDARDISED: str = "declared_standardised"
#: A `source_unit` that says the trait was standardised already (engine `effect_rescale._SAYS_STANDARDISED`).
_SAYS_STANDARDISED = re.compile(
    r"\bs\.?d\.?s?\b|standard[\s_-]*deviation|standardi[sz]|z[\s_-]*score|\brank|normali[sz]"
    r"|inverse[\s_-]*normal",
    re.IGNORECASE,
)
#: What a `divide_sd` Analysis's scale columns say after the rescale: SD units, the SD the build's estimator
#: measured from the Analysis's own SEs (`estimated_from_source_maf`), never a trait's own SD
#: (`source_provided`), and the source's unit as `original_effect_scale` (engine `effect_rescale._estimated_columns`).
DIVIDE_SD_METHOD: str = "estimated_from_source_maf"
#: The words a Release Erratum uses for a `divide_sd` Analysis's new scale: its SD is the one the study's SEs
#: imply, not the trait's own (engine ADR 0122, decision 15).
DIVIDE_SD_WORDS: str = bundle_module.DIVIDE_SD_WORDS
_TRAITS_OWN_SD = re.compile(r"trait'?s\s+own\s+(?:sd|standard\s+deviation)", re.IGNORECASE)
#: A clause that denies it ("this is not the trait's own SD") says what the erratum must, so it is allowed.
_DENIED = re.compile(r"\b(?:not|never|no|isn't|nor|neither|rather\s+than|instead\s+of)\b", re.IGNORECASE)
_CLAUSE_END = re.compile(r"[.;:!?\n]")
#: The longest region the read-back asks the engine for at once: a longer window is read in bands of this
#: span, so what one band holds in memory stays bounded.
READ_BACK_BAND_BP: int = 25_000
#: The most bands the read-back asks for. Each band is one engine query of each release (and of a Hybrid's
#: Dense Component), about 2 s of start-up apiece on OGS-00011 before any cell is read; this keeps the
#: read-back within minutes.
READ_BACK_MAX_BANDS: int = 64
#: The Top-Hit tier the read-back reads (the 5e-8 tier, which every release with Top-Hit Index holds).
READ_BACK_TOP_HIT_THRESHOLD: float = 5e-8
#: The most associations of one engine answer the read-back decodes and compares at once, for an answer it
#: cannot ask by region (`query-analysis --indexed-subset`): about a 25 kb band's worth on OGS-00011.
READ_BACK_BATCH_ROWS: int = 250_000
#: How many of a tier's rescaled rows the read-back holds to the associations they copy.
READ_BACK_TIER_SAMPLE: int = 6
#: How far a tier's SE and beta may sit from the association they copy: the engine's own `top_hits.se`
#: tolerance, since the tier is written from the decoded plane bit for bit.
TIER_COPY_RTOL: float = 1e-6
#: At most this many engine queries run at once during the read-back.
READ_BACK_WORKERS: int = 4
#: How far a read-back SE or beta may sit from its parent's times the factor: twice the relative
#: rounding of a `float16` SE, which the command rounds once more (ADR 0122).
READ_BACK_RTOL: float = 2.0 ** -10
#: The same beside a residual SE plane (`int8_residual`, OGS-00009). The command rescales it by moving
#: each Analysis's intercept, held to its factor within 5e-7 (engine `effect_rescale.INTERCEPT_RTOL`),
#: and every copy of an SE beside it is `float32`: so 5e-7, and one `float32` rounding of the SE and of
#: beta on each side. 2**-10 would pass two factors 0.086% apart exchanged (ukb-b-588 and ukb-b-1998);
#: the full OGS-00009 rescale came within 3.5e-7 over 365,107 cells (27 Dec 2026).
RESIDUAL_READ_BACK_RTOL: float = 5e-7 + 4 * 2.0 ** -24
#: The array beside a residual SE plane that only such a plane has (engine `effect_rescale._RESIDUAL_LEAVES`).
_RESIDUAL_COEFFICIENTS = "se_coefficients"


@dataclass(frozen=True)
class RescaleAcceptance:
    """The owner's acceptance of one effect-scale correction (`load_acceptance`, RESCALE_ACCEPTANCE_SCHEMA).

    `table` is the reviewed table `rescale-effects` read, as a path inside the Release Bundle and the
    sha256 of its bytes (`table_file`).
    """

    path: Path
    sha256: str
    store_id: str
    reason: str
    approved: Mapping[str, Any]
    registered: Release
    parent: Release
    candidate: Release
    table_path: str
    table_sha256: str
    erratum: str
    unsettled: tuple[str, ...]
    read_back: tuple[str, ...]
    outcome: str = EFFECT_SCALE_CORRECTED

    def table_file(self, bundle_root: Path) -> File:
        """The table, which the bundle keeps: a relative path that stays inside `bundle_root`."""
        relative = Path(self.table_path)
        where = (bundle_root / relative).resolve()
        if relative.is_absolute() or not where.is_relative_to(bundle_root.resolve()) or not where.is_file():
            raise CorrectionReviewRefused(
                f"the accepted table {self.table_path} is not a file inside the bundle {bundle_root}: the reviewed "
                "table is kept in the Release Bundle")
        return File(where, self.table_sha256)

    def record(self) -> dict[str, Any]:
        """What a Validation Record keeps of the acceptance, by value."""
        def release(r: Release) -> dict[str, Any]:
            return r.identity()

        return {
            "acceptance": {"path": str(self.path), "sha256": self.sha256},
            "outcome": self.outcome,
            "reason": self.reason,
            "approved": dict(self.approved),
            "registered": release(self.registered),
            "parent": release(self.parent),
            "candidate": release(self.candidate),
            "erratum": self.erratum,
            _UNSETTLED_KEY: list(self.unsettled),
            _READ_BACK_KEY: list(self.read_back),
        }


def _load_rescale(path: Path, data: bytes, document: Any) -> RescaleAcceptance:
    where = str(path)
    doc = _keys(document, _RESCALE_KEYS, where)
    approved = _keys(doc["approved"], frozenset({"by", "at", "where"}), f"{where}.approved")
    for key in ("by", "at", "where"):
        _text(approved[key], f"{where}.approved.{key}")
    table = _keys(doc["table"], _FILE_KEYS, f"{where}.table")
    unsettled = doc[_UNSETTLED_KEY]
    unsettled = () if unsettled == [] else _strings(unsettled, f"{where}.{_UNSETTLED_KEY}")
    if len(set(unsettled)) != len(unsettled):
        raise _refuse(f"{where}.{_UNSETTLED_KEY}", "names an Analysis twice")
    erratum = _text(doc["erratum"], f"{where}.erratum")
    unnamed = [aid for aid in unsettled if aid not in erratum]
    if unnamed:
        raise _refuse(f"{where}.erratum", f"does not name the unsettled {', '.join(unnamed)}: the Release Erratum "
                                          "lists every Analysis left on a scale the review could not settle")
    windows = doc[_READ_BACK_KEY]
    windows = () if windows == [] else _strings(windows, f"{where}.{_READ_BACK_KEY}")
    if not windows:
        raise _refuse(f"{where}.{_READ_BACK_KEY}", "names no region: the owner chooses where the read-back looks")
    for window in windows:
        match = _WINDOW.match(window)
        if match is None or int(match.group(2)) > int(match.group(3)):
            raise _refuse(f"{where}.{_READ_BACK_KEY}", f"{window!r} is not CHROM:START-END")
    if len(_bands(windows)) > READ_BACK_MAX_BANDS:
        raise _refuse(f"{where}.{_READ_BACK_KEY}", f"the regions span {len(_bands(windows))} bands of "
                      f"{READ_BACK_BAND_BP // 1000} kb, more than {READ_BACK_MAX_BANDS}: name narrower regions")
    return RescaleAcceptance(
        path=path.resolve(),
        sha256=hashlib.sha256(data).hexdigest(),
        store_id=_text(doc["store_id"], f"{where}.store_id"),
        reason=_text(doc["reason"], f"{where}.reason"),
        approved=dict(approved),
        registered=_release(doc["registered"], f"{where}.registered"),
        parent=_release(doc["parent"], f"{where}.parent"),
        candidate=_release(doc["candidate"], f"{where}.candidate"),
        table_path=_text(table["path"], f"{where}.table.path"),
        table_sha256=_sha256(table["sha256"], f"{where}.table.sha256"),
        erratum=erratum,
        unsettled=tuple(unsettled),
        read_back=tuple(windows),
    )


def rescale_table(table: File) -> dict[str, dict[str, str]]:
    """The accepted table's rows by Analysis id, from its accepted bytes: the engine's columns, each id once."""
    import csv
    import io

    try:
        text = table.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CorrectionReviewRefused(f"the table {table.path} is not UTF-8: {exc}") from exc
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter="\t")
    header = Counter(reader.fieldnames or ())
    if (not set(RESCALE_TABLE_COLUMNS) <= set(header) <= {*RESCALE_TABLE_COLUMNS, *RESCALE_OPTIONAL_COLUMNS}
            or max(header.values()) > 1):
        raise CorrectionReviewRefused(
            f"the table {table.path} has columns {reader.fieldnames}, not {list(RESCALE_TABLE_COLUMNS)} and any of "
            f"{list(RESCALE_OPTIONAL_COLUMNS)}, each once")
    rows: dict[str, dict[str, str]] = {}
    for row in reader:
        if None in row:
            raise CorrectionReviewRefused(f"the table {table.path} has a row with more cells than columns: "
                                          f"{row['analysis_id']!r}")
        values = {**dict.fromkeys(RESCALE_OPTIONAL_COLUMNS, ""),
                  **{key: (value or "").strip() for key, value in row.items()}}
        if not values["analysis_id"] or values["analysis_id"] in rows:
            raise CorrectionReviewRefused(f"the table {table.path} has a blank id or names {values['analysis_id']!r} twice")
        rows[values["analysis_id"]] = values
    if not rows:
        raise CorrectionReviewRefused(f"the table {table.path} names no Analysis")
    return rows


@dataclass(frozen=True)
class RescaleReview:
    """What `review_rescale` verified: the candidate's identity and map, and the engine's new lines by id."""

    candidate: dict[str, Any]
    identity: dict[str, Any]
    map: list[str]
    infos: dict[str, dict[str, Any]]
    lines: dict[str, Mapping[str, Any]]

    @property
    def factors(self) -> dict[str, float]:
        return {aid: float(line["factor"]) for aid, line in self.lines.items()}

    def summary(self) -> list[dict[str, Any]]:
        """Each rescaled Analysis, its basis, factor and scale columns before and after, in physical order."""
        order = {aid: i for i, aid in enumerate(self.map)}
        return [{"analysis_id": aid, "basis": line["basis"], "factor": float(line["factor"]),
                 "from": dict(line["from"]), "to": dict(line["to"]),
                 **{key: (dict(line[key]) if isinstance(line[key], Mapping) else line[key])
                    for key in _MEASURED_KEYS if key in line}}
                for aid, line in sorted(self.lines.items(), key=lambda item: order[item[0]])]

    def divided(self) -> list[str]:
        """The Analyses divided by the SD their own SEs imply (`divide_sd`), in physical order."""
        return [item["analysis_id"] for item in self.summary() if item["basis"] == "divide_sd"]


#: Every key a line may hold beyond `_RESCALE_LINE_KEYS`, in the order a review's summary keeps them.
_MEASURED_KEYS: tuple[str, ...] = (IMPLIED_SD, IMPLIED_AT, IMPLIED_ALL, SOURCE_UNIT, STORED_N_EVIDENCE, TYPED_N,
                                   FREQUENCY_PANEL, IMPLIED_BY_FREQUENCY, NUMERIC_ARGUMENT, BEYOND_TOLERANCE,
                                   TRAIT_SD, TRAIT_SD_EVIDENCE, SAMPLE_SIZE_EVIDENCE, FOLLOWS)


def _rescale_line_problems(line: Any) -> list[str]:
    """Why `line` is not one `rescale-effects` writes; empty when it is (engine `effect_rescale._is_line`).

    Its basis's shape and no other: a bare line; a `linear_0_1` line whose guard read the cells, with
    `implied_sd`; a `divide_sd` line, with `implied_sd` and the `source_unit` its table stated; a
    `correct_sd` line, whose `implied_sd` carries the stored N it used and its frequency floor, with
    the same cells at the recorded `sample_size`, every frequency's cells, the `stored_n_evidence`
    its table stated, the `n` it typed where it typed one, and, where its frequencies are a panel's,
    the panel and `implied_sd` by frequency band; an `undo_estimate` line, whose `implied_sd` is
    measured as a `correct_sd` line's is, with the source's words (`source_unit`) or the argument from
    its numbers, and why that SD is far from 1 where it is; a `known_sd` line, which read no cell, with
    the trait's SD and its evidence. Any line may record a sample size, with
    its evidence, and name the line it follows.
    """
    if not isinstance(line, Mapping) or not _RESCALE_LINE_KEYS <= set(line):
        return [f"{line!r:.160} is not a line {RESCALE_COMMAND} writes, with at least {sorted(_RESCALE_LINE_KEYS)}"]
    extra = frozenset(line) - _RESCALE_LINE_KEYS
    allowed = _EXTRA_LINE_KEYS.get(str(line["basis"]), frozenset({frozenset()}))
    if extra - _ANY_LINE_KEYS not in allowed:
        return [_shape_problem(line, extra)]
    problems = _extra_problems(line, extra)
    factor = line["factor"]
    if isinstance(factor, bool) or not isinstance(factor, (int, float)) or not 0 < factor < float("inf"):
        problems.append(f"its factor {factor!r} is not a positive finite number")
    if line["basis"] not in RESCALE_BASES:
        problems.append(f"its basis {line['basis']!r} is none of {sorted(RESCALE_BASES)}")
    elif line["basis"] in _MOVES_NO_CELL and factor != 1.0:
        problems.append(f"a {line['basis']} correction has factor 1, not {factor!r}")
    problems += _side_problems(line)
    for key in ("analysis_id", "source", "reason", "opengwasdb_version", "at"):
        if not isinstance(line[key], str) or not line[key]:
            problems.append(f"its {key} is {line[key]!r}, not a non-empty string")
    if line["basis"] == "divide_sd" and not problems:
        problems += _divided_problems(line)
    if line["basis"] == "correct_sd" and not problems:
        problems += _corrected_problems(line)
    if line["basis"] == "undo_estimate" and not problems:
        problems += _undone_problems(line)
    if line["basis"] == "known_sd" and not problems:
        problems += _known_sd_problems(line)
    if line["basis"] in _KEEPS_SCALE and not problems:
        problems += _kept_scale_problems(line)
    return problems or _label_problems(line)


def _side_problems(line: Mapping[str, Any]) -> list[str]:
    """Why a line's `from` and `to` are not the same columns, the scale columns and, on a line that records a
    sample size, the N's, and on one that sets a label, all five; and why it states the evidence for an N it does not record, or none for one it does."""
    found = []
    for side in ("from", "to"):
        if not isinstance(line[side], Mapping) or frozenset(line[side]) not in _SIDE_KEYS:
            found.append(f"its {side!r} is not the scale columns {list(EFFECT_SCALE_COLUMNS)}, with {list(N_COLUMNS)} "
                         f"only where it records a sample size and all of {list(EFFECT_LABEL_COLUMNS)} only where it "
                         "sets one")
    if found:
        return found
    before, after = line["from"], line["to"]
    if set(before) != set(after):
        return [f"its 'from' and 'to' hold different columns: {sorted(set(before) ^ set(after))}"]
    if (SAMPLE_SIZE in after) != (SAMPLE_SIZE_EVIDENCE in line):
        return [f"it records a {SAMPLE_SIZE} exactly where it states its {SAMPLE_SIZE_EVIDENCE}, and one is absent"]
    if SAMPLE_SIZE not in after:
        return []
    if not _WHOLE.fullmatch(str(after[SAMPLE_SIZE])):
        found.append(f"its {SAMPLE_SIZE} {after[SAMPLE_SIZE]!r} is not a whole number of people")
    if N_COLUMNS[1] in after and after[N_COLUMNS[1]] != after[SAMPLE_SIZE]:
        found.append(f"its {N_COLUMNS[1]} {after[N_COLUMNS[1]]!r} is not its {SAMPLE_SIZE} {after[SAMPLE_SIZE]!r}")
    return found


def _shape_problem(line: Mapping[str, Any], extra: frozenset[str]) -> str:
    """Why a line's keys beyond the bare line's are not its basis's."""
    basis = line["basis"]
    extra = extra - _ANY_LINE_KEYS
    unknown = sorted(extra - set(_MEASURED_KEYS))
    if unknown:
        return f"{line!r:.160} is not a line {RESCALE_COMMAND} writes: it adds {unknown}"
    if basis == "divide_sd":
        return f"divide_sd needs implied_sd and source_unit, and the line holds {sorted(extra) or 'neither'}"
    if basis == "correct_sd":
        return (f"correct_sd needs {sorted(_CORRECT_SD_KEYS)}, {TYPED_N} where its table typed one, and "
                f"{FREQUENCY_PANEL} with {IMPLIED_BY_FREQUENCY} together where its frequencies are a panel's, and the "
                f"line holds {sorted(extra) or 'none of them'}")
    if basis == "undo_estimate":
        return (f"undo_estimate needs {IMPLIED_SD}, one of {SOURCE_UNIT} and {NUMERIC_ARGUMENT}, and {BEYOND_TOLERANCE} "
                f"only where its table stated it, and the line holds {sorted(extra) or 'none of them'}")
    if basis == "known_sd":
        return f"known_sd needs {TRAIT_SD} and {TRAIT_SD_EVIDENCE}, and the line holds {sorted(extra) or 'neither'}"
    if extra & {TRAIT_SD, TRAIT_SD_EVIDENCE}:
        return f"{sorted(extra & {TRAIT_SD, TRAIT_SD_EVIDENCE})} are stated for known_sd only, not {basis!r}"
    only_undoing = {NUMERIC_ARGUMENT, BEYOND_TOLERANCE}
    if extra & only_undoing:
        return f"{sorted(extra & only_undoing)} are stated for undo_estimate only, not {basis!r}"
    only_correcting = {IMPLIED_AT, IMPLIED_ALL, STORED_N_EVIDENCE, TYPED_N, FREQUENCY_PANEL, IMPLIED_BY_FREQUENCY}
    if extra & only_correcting:
        return f"{sorted(extra & only_correcting)} are stated for correct_sd only, not {basis!r}"
    if SOURCE_UNIT in extra:
        return f"source_unit is stated for divide_sd and undo_estimate only, not {basis!r}"
    return f"implied_sd is stated for linear_0_1, divide_sd, correct_sd and undo_estimate only, not {basis!r}"


def _extra_problems(line: Mapping[str, Any], extra: frozenset[str]) -> list[str]:
    """Why what a line holds beyond the bare line's is not what the engine writes there."""
    correcting = line["basis"] == "correct_sd"
    at_own_n = correcting or line["basis"] == "undo_estimate"
    problems: list[str] = []
    if IMPLIED_SD in extra:
        problems += _implied_problems(line[IMPLIED_SD], with_n=at_own_n, floored=at_own_n)
    if IMPLIED_AT in extra:
        problems += _implied_problems(line[IMPLIED_AT], key=IMPLIED_AT)
    if IMPLIED_ALL in extra:
        problems += _implied_problems(line[IMPLIED_ALL], key=IMPLIED_ALL, with_n=True)
    if SOURCE_UNIT in extra and line["basis"] == "divide_sd":
        problems += _unit_problems(line[SOURCE_UNIT])
    problems += [f"its {key} is {line[key]!r:.80}, not the text its table stated"
                 for key in (SOURCE_UNIT, NUMERIC_ARGUMENT, BEYOND_TOLERANCE, TRAIT_SD, TRAIT_SD_EVIDENCE,
                             SAMPLE_SIZE_EVIDENCE, FOLLOWS)
                 if key in extra and not (isinstance(line[key], str) and line[key].strip())]
    if STORED_N_EVIDENCE in extra:
        evidence = line[STORED_N_EVIDENCE]
        if not isinstance(evidence, str) or not evidence.strip():
            problems.append(f"{STORED_N_EVIDENCE} is {evidence!r:.80}, not the evidence its table stated")
    if TYPED_N in extra and not (isinstance(line[TYPED_N], str) and _WHOLE.fullmatch(line[TYPED_N])):
        problems.append(f"its {TYPED_N} {line[TYPED_N]!r:.40} is not a whole number of people as the table typed it")
    if FREQUENCY_PANEL in extra:
        problems += _panel_problems(line[FREQUENCY_PANEL], line.get(STORED_N_EVIDENCE))
    if IMPLIED_BY_FREQUENCY in extra:
        problems += _bands_problems(line[IMPLIED_BY_FREQUENCY])
    if correcting and not problems:
        problems += _agreement_problems(line)
    return problems


def _agreement_problems(line: Mapping[str, Any]) -> list[str]:
    """Where a `correct_sd` line's measurements are not of one sample (engine `effect_rescale._measurements_agree`):
    every frequency's cells at least the floored ones, and, where it typed an N, both measured by it alone."""
    implied, every = line[IMPLIED_SD], line[IMPLIED_ALL]
    found: list[str] = []
    if every["cells"] < implied["cells"]:
        found.append(f"{IMPLIED_ALL} has {every['cells']} cells, fewer than the {implied['cells']} above its floor")
    if TYPED_N in line:
        typed = int(line[TYPED_N])
        alone = {"min": typed, "median": float(typed), "max": typed}
        if implied["n"] != alone or every["n"] != alone:
            found.append(f"its {TYPED_N} {typed} is not the one N its measurements used: {implied['n']}, {every['n']}")
    if IMPLIED_BY_FREQUENCY in line:
        found += _flat_problems(line[IMPLIED_BY_FREQUENCY], implied)
    return found


def _panel_problems(panel: Any, evidence: Any) -> list[str]:
    """Why `panel` is not the one a `correct_sd` line names: its `ld_panel_id` and `ancestry`, each a string,
    both named by the evidence its table stated (engine `effect_rescale._no_panel`)."""
    if not isinstance(panel, Mapping) or set(panel) != _PANEL_KEYS or not all(
            isinstance(panel[key], str) and panel[key] for key in _PANEL_KEYS):
        return [f"{FREQUENCY_PANEL} is not {{ancestry, ld_panel_id}}, each a string: {panel!r:.120}"]
    text = evidence if isinstance(evidence, str) else ""
    unnamed = [what for what in (panel["ld_panel_id"], panel["ancestry"])
               if not re.search(rf"(?<!\w){re.escape(what)}(?!\w)", text, re.IGNORECASE)]
    return [f"its {STORED_N_EVIDENCE} does not name {' and '.join(unnamed)}, the panel whose frequencies it was "
            "measured from"] if unnamed else []


def _bands_problems(bands: Any) -> list[str]:
    """Why `bands` is not `implied_sd` by frequency band: one measurement at each cell's own N in each of the
    `FREQUENCY_BANDS`, in order, and `within`, the limit they were held to (engine `effect_rescale._is_bands`)."""
    if not isinstance(bands, Mapping) or set(bands) != {"bands", "within"}:
        return [f"{IMPLIED_BY_FREQUENCY} is not {{bands, within}}: {bands!r:.120}"]
    within, measured = bands["within"], bands["bands"]
    found = [] if type(within) is float and 0 < within < 1 else [
        f"{IMPLIED_BY_FREQUENCY}.within {within!r} is not a limit between 0 and 1"]
    if not isinstance(measured, list) or len(measured) != len(FREQUENCY_BANDS):
        return [*found, f"{IMPLIED_BY_FREQUENCY}.bands is not one measurement in each of {list(FREQUENCY_BANDS)}"]
    for band, edges in zip(measured, FREQUENCY_BANDS, strict=True):
        key = f"{IMPLIED_BY_FREQUENCY} {edges[0]}-{edges[1]}"
        if not isinstance(band, Mapping) or set(band) != _BAND_KEYS or (band["maf_min"], band["maf_max"]) != edges:
            found.append(f"{key} is not {{{', '.join(sorted(_BAND_KEYS))}}} between {edges}: {band!r:.120}")
        else:
            found += _implied_problems({k: band[k] for k in _BAND_KEYS - {"maf_min", "maf_max"}}, key=key,
                                       with_n=True)
    return found


def _flat_problems(bands: Mapping[str, Any], implied: Mapping[str, Any]) -> list[str]:
    """Where a panel line's bands do not divide `implied_sd`'s cells, or a band's SD is past the limit recorded
    (engine `effect_rescale._flat`)."""
    found = []
    cells = sum(band["cells"] for band in bands["bands"])
    if cells != implied["cells"]:
        found.append(f"{IMPLIED_BY_FREQUENCY} holds {cells} cells, not the {implied['cells']} of {IMPLIED_SD}")
    found += [f"{IMPLIED_BY_FREQUENCY}'s SD {band['sd']!r} between {band['maf_min']} and {band['maf_max']} is not "
              f"within {bands['within']:.0%} of {implied['sd']!r}" for band in bands["bands"]
              if not abs(band["sd"] / implied["sd"] - 1.0) <= bands["within"]]
    return found


def _corrected_problems(line: Mapping[str, Any]) -> list[str]:
    """Where a `correct_sd` line's columns are not those of a build that estimated the SD at each variant's own N:
    an SD a build estimated from the source's frequencies before (`CORRECT_SD_METHOD`), and after it that SD times
    the implied one as `analyses.tsv` holds it (six significant figures), the factor exactly the old over the new,
    the dispersion the old SD times the measurement's, and every other scale column as it was."""
    before, after, implied, aid = line["from"], line["to"], line[IMPLIED_SD], line["analysis_id"]
    found = [f"{aid}: correct_sd changes only {sorted(_CORRECTED_COLUMNS)}, and its {column} goes from "
             f"{before[column]!r} to {after[column]!r}"
             for column in EFFECT_SCALE_COLUMNS if column not in _CORRECTED_COLUMNS and before[column] != after[column]]
    method = PANEL_SD_METHOD if FREQUENCY_PANEL in line else CORRECT_SD_METHOD
    if before["original_sd_method"] != method or before["stored_effect_scale"] != "sd":
        whose = "a panel's" if FREQUENCY_PANEL in line else "the source's"
        found.append(f"{aid}: correct_sd corrects an SD estimated from {whose} frequencies ({method!r}) of an 'sd' "
                     f"Analysis, not a {before['stored_effect_scale']!r} one with {before['original_sd_method']!r}")
    try:
        divided_by = float(before["original_sd"])
    except ValueError:
        divided_by = math.nan
    if found or not (math.isfinite(divided_by) and divided_by > 0):
        return found or [f"{aid}: correct_sd's original_sd {before['original_sd']!r} is no SD it was divided by"]
    sd_text, dispersion_text = f"{divided_by * implied['sd']:.6g}", f"{divided_by * implied['dispersion']:.6g}"
    if after["original_sd"] != sd_text:
        found.append(f"{aid}: correct_sd records original_sd {sd_text!r}, {before['original_sd']} times the implied "
                     f"SD {implied['sd']!r}, not {after['original_sd']!r}")
    elif not math.isclose(line["factor"], divided_by / float(sd_text), rel_tol=1e-12):
        found.append(f"{aid}: correct_sd's factor {line['factor']!r} is not {before['original_sd']} over {sd_text}")
    if after["original_sd_dispersion"] != dispersion_text:
        found.append(f"{aid}: correct_sd records original_sd_dispersion {dispersion_text!r}, not "
                     f"{after['original_sd_dispersion']!r}")
    return found


def _implied_problems(implied: Any, *, key: str = IMPLIED_SD, with_n: bool = False, floored: bool = False
                      ) -> list[str]:
    """Why `implied` is not the engine's measurement at `key`: `sd` finite and positive, `dispersion` finite and
    not negative, `cells` a whole number of at least `MIN_IMPLIED_CELLS` (engine `effect_rescale._is_implied`);
    `with_n`, the stored N it used, whole least and most and a median between (`_is_stored_n`); `floored`, the
    least minor allele frequency its cells kept to, above 0 and at most 0.5 (`_is_implied_at_own_n`)."""
    keys = _IMPLIED_KEYS | ({"n"} if with_n else set()) | ({"maf_min"} if floored else set())
    if not isinstance(implied, Mapping) or set(implied) != keys:
        return [f"{key} is not {{{', '.join(sorted(keys))}}}: {implied!r:.120}"]
    found: list[str] = []
    sd, dispersion, cells = implied["sd"], implied["dispersion"], implied["cells"]
    if type(sd) is not float or not 0 < sd < math.inf:
        found.append(f"{key}.sd {sd!r} is not a finite positive number")
    if type(dispersion) is not float or not 0 <= dispersion < math.inf:
        found.append(f"{key}.dispersion {dispersion!r} is not a finite number of at least 0")
    if type(cells) is not int or cells < MIN_IMPLIED_CELLS:
        found.append(f"{key}.cells {cells!r} is not a whole number of at least {MIN_IMPLIED_CELLS}")
    if with_n:
        found += _stored_n_problems(implied["n"], key)
    if floored and not (type(implied["maf_min"]) is float and 0 < implied["maf_min"] <= 0.5):
        found.append(f"{key}.maf_min {implied['maf_min']!r} is not a minor allele frequency above 0 and at most 0.5")
    return found


def _stored_n_problems(n: Any, key: str) -> list[str]:
    """Why `n` is not the stored N a measurement used: whole least and most, a median between them."""
    if not isinstance(n, Mapping) or set(n) != _STORED_N_KEYS:
        return [f"{key}.n is not {{max, median, min}}: {n!r:.80}"]
    least, median, most = n["min"], n["median"], n["max"]
    if type(least) is not int or type(most) is not int or type(median) is not float or not 1 <= least <= median <= most:
        return [f"{key}.n {dict(n)} is not whole least and most N with a median between them"]
    return []


def _unit_problems(unit: Any) -> list[str]:
    """Why `unit` is not a raw unit a source measured a trait in: blank, not text, or one that says the trait was
    standardised before its model, which leaves no SD to divide by."""
    if not isinstance(unit, str) or not unit.strip() or any(ord(char) < 32 for char in unit):
        return [f"source_unit is {unit!r}, not the unit the source measured the trait in"]
    if _SAYS_STANDARDISED.search(unit):
        return [f"source_unit {unit!r} says the trait was standardised before its model: divide_sd has no SD to "
                "divide by"]
    return []


def _divided_problems(line: Mapping[str, Any]) -> list[str]:
    """Where a `divide_sd` line's corrected columns would read as anything but SD units per the SD the Analysis's
    own SEs imply, of a trait in the stated unit: its `original_sd` is that SD as `analyses.tsv` holds it (six
    significant figures), its factor exactly one over it, and its method the estimator's, never a trait's own SD."""
    after, implied, aid = line["to"], line[IMPLIED_SD], line["analysis_id"]
    found: list[str] = []
    if after["stored_effect_scale"] != "sd":
        found.append(f"{aid}: divide_sd gives stored_effect_scale 'sd', not {after['stored_effect_scale']!r}")
    if after["original_sd_method"] != DIVIDE_SD_METHOD:
        found.append(f"{aid}: divide_sd records original_sd_method {DIVIDE_SD_METHOD!r}, an SD estimated from the "
                     f"study's SEs, not {after['original_sd_method']!r}: it is never the trait's own SD")
    if after["original_effect_scale"] != line[SOURCE_UNIT]:
        found.append(f"{aid}: divide_sd records its source_unit {line[SOURCE_UNIT]!r} as original_effect_scale, "
                     f"not {after['original_effect_scale']!r}")
    sd_text = f"{implied['sd']:.6g}"
    if after["original_sd"] != sd_text:
        found.append(f"{aid}: divide_sd records original_sd {sd_text!r}, the implied SD it divided by, not "
                     f"{after['original_sd']!r}")
    elif not math.isclose(line["factor"], 1.0 / float(sd_text), rel_tol=1e-12):
        found.append(f"{aid}: divide_sd's factor {line['factor']!r} is not one over its original_sd {sd_text}")
    return found


def _undone_problems(line: Mapping[str, Any]) -> list[str]:
    """Where an `undo_estimate` line's columns are not those of a source per SD: an SD a build estimated before
    (`ESTIMATED_SD_METHODS`), which is exactly its factor, and after it SD units declared standardised, with no SD
    divided by (engine `effect_rescale._undo_agrees`)."""
    before, after, aid = line["from"], line["to"], line["analysis_id"]
    found: list[str] = []
    if before["stored_effect_scale"] != "sd" or before["original_sd_method"] not in ESTIMATED_SD_METHODS:
        found.append(f"{aid}: undo_estimate undoes an SD a build estimated for an 'sd' Analysis, not "
                     f"{before['original_sd_method']!r} of a {before['stored_effect_scale']!r} one")
    try:
        divided_by = float(before["original_sd"])
    except ValueError:
        divided_by = math.nan
    if line["factor"] != divided_by:
        found.append(f"{aid}: undo_estimate's factor {line['factor']!r} is not the original_sd "
                     f"{before['original_sd']!r} it undoes")
    wanted = {"stored_effect_scale": "sd", "original_effect_scale": "sd", "original_sd": "",
              "original_sd_method": DECLARED_STANDARDISED, "original_sd_dispersion": ""}
    found += [f"{aid}: undo_estimate records {column} {value!r}, not {after[column]!r}"
              for column, value in wanted.items() if after[column] != value]
    return found + _kept_problems(line, ("n_cases", "n_controls"))


def _known_sd_problems(line: Mapping[str, Any]) -> list[str]:
    """Where a `known_sd` line is not one of an `sd` Analysis put per its trait's stated SD: that SD in its evidence,
    a factor of the SD a build divided by, or 1, over it, and the columns of a source that gave it, or, for a trait
    its study standardised, of a source per SD (engine `known_sd.known_sd_line_agrees`)."""
    before, after, aid = line["from"], line["to"], line["analysis_id"]
    sd, evidence = line[TRAIT_SD], line[TRAIT_SD_EVIDENCE]
    if not _SD_DECIMAL.fullmatch(sd) or float(sd) <= 0:
        return [f"{aid}: its {TRAIT_SD} {sd!r} is no SD: a plain positive decimal, {STANDARDISED_SD} for a trait its "
                "study standardised"]
    if sd != STANDARDISED_SD and not re.search(rf"(?<![\d.]){re.escape(sd)}(?!\.?\d)", evidence):
        return [f"{aid}: its {TRAIT_SD_EVIDENCE} does not state its {TRAIT_SD} {sd}"]
    if before["stored_effect_scale"] != "sd" or before["original_sd_method"] == "source_provided":
        return [f"{aid}: known_sd corrects an 'sd' Analysis whose source gave no SD, not a "
                f"{before['stored_effect_scale']!r} one whose original_sd_method is {before['original_sd_method']!r}"]
    try:
        divided_by = float(before["original_sd"] or 1)
    except ValueError:
        divided_by = math.nan
    found: list[str] = []
    if not math.isclose(line["factor"], divided_by / float(sd), rel_tol=1e-12):
        found.append(f"{aid}: known_sd's factor {line['factor']!r} is not the original_sd "
                     f"{before['original_sd']!r} it undoes over its {TRAIT_SD} {sd}")
    standardised = sd == STANDARDISED_SD
    wanted = {"stored_effect_scale": "sd", "original_sd": "" if standardised else sd, "original_sd_dispersion": "",
              "original_sd_method": DECLARED_STANDARDISED if standardised else "source_provided",
              "original_effect_scale": "sd" if standardised else before["original_effect_scale"]}
    found += [f"{aid}: known_sd records {column} {value!r}, not {after[column]!r}"
              for column, value in wanted.items() if after[column] != value]
    return found + _kept_problems(line, ("n_cases", "n_controls"))


def _label_problems(line: Mapping[str, Any]) -> list[str]:
    """Where a line's effect labels are not ones a run writes (engine `effect_relabel.line_labels_agree`): text, there
    on a `labels_only` line and one that enters `source_units`, and never on a `sample_size_only` one. Which words
    each may hold is the engine's to judge: it holds the row it writes, and `validate` the release, to a build's rules."""
    aid, basis, before, after = line["analysis_id"], line["basis"], line["from"], line["to"]
    entered = after["stored_effect_scale"] == SOURCE_UNITS != before["stored_effect_scale"]
    if EFFECT_LABEL_COLUMNS[0] not in after:
        return [f"{aid}: {basis if basis == 'labels_only' else 'a line that gives ' + SOURCE_UNITS} sets effect "
                "labels, and the line holds none"] if basis == "labels_only" or entered else []
    if basis == "sample_size_only":
        return [f"{aid}: sample_size_only sets no effect label, and the line holds them"]
    found = [f"{aid}: its {column} is {side[column]!r}, not text" for side in (before, after)
             for column in EFFECT_LABEL_COLUMNS if not isinstance(side[column], str)]
    if after["stored_effect_scale"] == SOURCE_UNITS and not after["effect_unit"]:
        found.append(f"{aid}: its effects are in {SOURCE_UNITS} and its effect_unit names none")
    return found


def _kept_scale_problems(line: Mapping[str, Any]) -> list[str]:
    """Where a line whose basis keeps the scale (`_KEEPS_SCALE`) changes a scale column other than the N's kind, or a
    `sample_size_only` one records no sample size."""
    found = [f"{line['analysis_id']}: sample_size_only records no {SAMPLE_SIZE}"] if (
        line["basis"] == "sample_size_only" and SAMPLE_SIZE not in line["to"]) else []
    return found + _kept_problems(line, [c for c in EFFECT_SCALE_COLUMNS if c != SAMPLE_SIZE_KIND])


def _kept_problems(line: Mapping[str, Any], columns: Sequence[str]) -> list[str]:
    """The `columns` a line changes that its basis keeps."""
    return [f"{line['analysis_id']}: {line['basis']} keeps {column}, which goes from {line['from'][column]!r} to "
            f"{line['to'][column]!r}" for column in columns if line["from"][column] != line["to"][column]]


def _chain_problems(held: Sequence[Mapping[str, Any]], new: Sequence[Mapping[str, Any]]) -> list[str]:
    """Where a new line does not chain to what the release records of its Analysis (engine
    `effect_rescale._chain_faults`): it starts from what the Analysis's last line wrote, on the columns both hold,
    and a line that moves cells follows that line, by its `at`, exactly where an earlier line moved them."""
    last: dict[str, Mapping[str, Any]] = {}
    rescaled: set[str] = set()
    found: list[str] = []
    for i, line in enumerate([*held, *new]):
        aid = str(line["analysis_id"])
        before = last.get(aid)
        wanted = before["at"] if before is not None and aid in rescaled and line["basis"] not in _MOVES_NO_CELL else None
        if i >= len(held):
            if line.get(FOLLOWS) != wanted:
                found.append(f"{aid}: its line follows {line.get(FOLLOWS)!r}, not {wanted!r}, the line that last "
                             "rescaled it")
            drifted = [c for c in line["from"] if before is not None and c in before["to"]
                       and line["from"][c] != before["to"][c]]
            if drifted:
                found.append(f"{aid}: its line does not start from what the line before it wrote: {drifted}")
        last[aid] = line
        if line["factor"] != 1.0:
            rescaled.add(aid)
    return found


def rescale_lines(candidate: Mapping[str, Any], parent: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The lines of the candidate's `provenance.effect_rescale` that its parent does not hold.

    The engine appends a run's lines after those the release already records, so the parent's
    lines must be the record's first ones, unchanged. A missing record, or one not in the
    engine's shape, refuses: the factor is read from the engine, never typed or derived here.
    """
    record = (candidate.get("provenance") or {}).get(RESCALE_RECORD)
    if record is None:
        raise CorrectionReviewRefused(
            f"the candidate carries no provenance.{RESCALE_RECORD}: it is not a release {RESCALE_COMMAND} wrote, "
            "and its factors cannot be read")
    if (not isinstance(record, Mapping) or set(record) != {"command", "analyses"}
            or record["command"] != RESCALE_COMMAND or not isinstance(record["analyses"], list)):
        raise CorrectionReviewRefused(
            f"the candidate's provenance.{RESCALE_RECORD} is {record!r:.200}, not the record {RESCALE_COMMAND} writes")
    held = ((parent.get("provenance") or {}).get(RESCALE_RECORD) or {}).get("analyses") or []
    lines = record["analyses"]
    if lines[:len(held)] != list(held):
        raise CorrectionReviewRefused(
            f"the candidate's provenance.{RESCALE_RECORD} does not begin with its parent's {len(held)} line(s): a "
            "rescale adds lines, and never changes or drops one")
    new = lines[len(held):]
    problems = [f"provenance.{RESCALE_RECORD} line {len(held) + i}: {p}"
                for i, line in enumerate(new) for p in _rescale_line_problems(line)]
    problems = problems or _chain_problems(held, new)
    if problems:
        raise CorrectionReviewRefused("; ".join(problems[:10]))
    return new


#: What a table's row states that its line carries as stated, by the one name both use.
_STATED_KEYS: tuple[str, ...] = (SOURCE_UNIT, STORED_N_EVIDENCE, TYPED_N, NUMERIC_ARGUMENT, BEYOND_TOLERANCE,
                                 TRAIT_SD, TRAIT_SD_EVIDENCE, SAMPLE_SIZE_EVIDENCE, FOLLOWS)


def _accepted_count(row: Mapping[str, str], count: str, before: Mapping[str, str]) -> str:
    """The case count the accepted table gives: blank where both its cells say it is not known on a ratio scale, and
    otherwise as typed, so a lone `unknown` is one no line records."""
    unknown = row["n_cases"] == row["n_controls"] == UNKNOWN_COUNT and row["stored_effect_scale"] in _LOG_SCALES
    return "" if unknown else row[count] or before[count]


def _accepted_labels(line: Mapping[str, Any], row: Mapping[str, str]) -> dict[str, tuple[str, str]]:
    """Each effect label as the line records it and as the accepted table gives it: none on either side where neither
    sets one."""
    before, after = line["from"], line["to"]
    stated = any(row.get(column) for column in EFFECT_LABEL_COLUMNS)
    if not stated and EFFECT_LABEL_COLUMNS[0] in after:
        return {column: (after[column], "") for column in EFFECT_LABEL_COLUMNS if after[column]} or {
            "effect labels": ("blank ones", "")}
    return {column: (after.get(column, ""), row.get(column) or before.get(column, ""))
            for column in EFFECT_LABEL_COLUMNS} if stated else {}


def rescale_record_errors(lines: Sequence[Mapping[str, Any]], table: Mapping[str, Mapping[str, str]]) -> list[str]:
    """Where the engine's new lines and the accepted table disagree: the ids, and each line's basis, target
    scale, counts, source and reason, and everything it stated in an optional column. A blank count, sample size,
    kind or label in the table is the one the release already held, and `unknown` counts are recorded blank."""
    named = Counter(str(line["analysis_id"]) for line in lines)
    found = [f"the engine's record names {aid} {n} times in one run" for aid, n in sorted(named.items()) if n > 1]
    extra, absent = sorted(set(named) - set(table)), sorted(set(table) - set(named))
    if extra:
        found.append(f"the engine's record rescaled {extra[:10]}, which the accepted table does not name")
    if absent:
        found.append(f"the accepted table names {absent[:10]}, which the engine's record did not rescale")
    for line in lines:
        row = table.get(str(line["analysis_id"]))
        if row is None:
            continue
        aid, after = line["analysis_id"], line["to"]
        expected = {
            "basis": (line["basis"], row["basis"]),
            "stored_effect_scale": (after["stored_effect_scale"], row["stored_effect_scale"]),
            **{count: (after[count], _accepted_count(row, count, line["from"])) for count in ("n_cases", "n_controls")},
            **_accepted_labels(line, row),
            "source": (line["source"], row["source"]),
            "reason": (line["reason"], row["reason"]),
            **{key: (line.get(key, ""), row.get(key, "")) for key in _STATED_KEYS},
            SAMPLE_SIZE: (after.get(SAMPLE_SIZE, ""), row.get(SAMPLE_SIZE, "")),
        }
        if line["basis"] == "undo_estimate":
            expected[SD_TO_UNDO] = (line["from"]["original_sd"], row.get(SD_TO_UNDO, ""))
        elif row.get(SD_TO_UNDO):
            expected[SD_TO_UNDO] = ("", row[SD_TO_UNDO])
        if row.get(SAMPLE_SIZE_KIND) or line["basis"] in ("undo_estimate", "known_sd", *_KEEPS_SCALE):
            # Another basis may change the kind itself, as a log odds one makes it case_control.
            expected[SAMPLE_SIZE_KIND] = (after[SAMPLE_SIZE_KIND],
                                          row.get(SAMPLE_SIZE_KIND) or line["from"][SAMPLE_SIZE_KIND])
        found += [f"{aid}: the engine's record has {field} {recorded!r}, the accepted table {accepted!r}"
                  for field, (recorded, accepted) in expected.items() if recorded != accepted]
    return found


def _rescale_lineage_errors(candidate: Mapping[str, Any], parent: Mapping[str, Any], parent_fingerprint: Any,
                            n_analyses: int) -> list[str]:
    """The candidate's lineage is its parent's with exactly one `rescale-effects` step after it, keeping
    every Analysis: a rescale stands alone (ADR 0046 §10), never beside an Increment or another change."""
    held = (parent.get("provenance") or {}).get("lineage") or []
    lineage = (candidate.get("provenance") or {}).get("lineage")
    if not isinstance(lineage, list) or len(lineage) != len(held) + 1 or lineage[:-1] != list(held):
        steps = [e.get("tool") for e in lineage[len(held):]] if isinstance(lineage, list) else lineage
        return [f"the candidate's lineage is not its parent's with one {RESCALE_COMMAND} step after it: it adds "
                f"{steps!r}"]
    last = lineage[-1]
    if not isinstance(last, Mapping):
        return [f"the candidate's last lineage entry is {last!r}"]
    found: list[str] = []
    if last.get("tool") != RESCALE_COMMAND:
        found.append(f"the candidate's last lineage step is {last.get('tool')!r}, not {RESCALE_COMMAND}")
    if last.get("source_release_id") != parent.get("release_id"):
        found.append(f"the candidate was rescaled from {last.get('source_release_id')!r}, not the live Store "
                     f"{parent.get('release_id')!r}")
    if dict(last.get("source_fingerprint") or {}) != dict(parent_fingerprint or {}):
        found.append("the candidate's lineage records another fingerprint for its parent than the live Store's")
    if last.get("added") or last.get("dropped") or last.get("increment_release_id") is not None:
        found.append(f"the candidate's last step adds {last.get('added')!r}, drops {last.get('dropped')!r} or names "
                     f"Increment {last.get('increment_release_id')!r}: an effect-scale correction stands alone "
                     "(ADR 0046 §10), and an Increment is its own release")
    if not last.get("n_analyses_before") == last.get("n_analyses_after") == n_analyses:
        found.append(f"the candidate's last step records {last.get('n_analyses_before')!r} Analyses before and "
                     f"{last.get('n_analyses_after')!r} after, not {n_analyses} both")
    return found


def review_rescale(acceptance: RescaleAcceptance, table: File, *, live: Path, staged: Path,
                   runner: Runner | None = None) -> RescaleReview:
    """Hold the live Store and the staged rescaled release to `acceptance` and its table.

    Each release is read once, through `opengwasdb info --fingerprint --analysis-map`, side by
    side; no content digest is taken, so no plane is read (the owner's ruling of 12 Dec 2026 on a
    targeted repair: the file inventory, the rules that read what was written, and a read-back).
    Raises `CorrectionReviewRefused` naming every disagreement found.
    """
    accepted = rescale_table(table)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {what: pool.submit(_info, path, what, runner) for what, path in
                   (("live Store", live), ("candidate", staged))}
        parent, candidate = futures["live Store"].result(), futures["candidate"].result()
    found = [*_identity_errors(parent, acceptance.parent, "live Store"),
             *_identity_errors(candidate, acceptance.candidate, "candidate")]
    for what, info in (("live Store", parent), ("candidate", candidate)):
        if info.get("store_id") != acceptance.store_id:
            found.append(f"the {what} is Store {info.get('store_id')!r}, not {acceptance.store_id}")
        if info.get("completion_state") != REFERENCE_COMPLETED:
            # A correction replaces the completion phase's Store; an Observed-Only one is a build phase's.
            found.append(f"the {what} is {info.get('completion_state')!r}, not Reference-Completed: an effect-scale "
                         "correction replaces a Reference-Completed Store only")
    if candidate.get("format_version") != parent.get("format_version"):
        found.append(f"the candidate is format {candidate.get('format_version')!r}, not the live Store's "
                     f"{parent.get('format_version')!r}")
    if candidate.get("release_id") == parent.get("release_id"):
        found.append("the candidate reuses its parent's release_id; a correction is a fresh release")
    if found:
        raise CorrectionReviewRefused("; ".join(found))
    ids = map_ids(parent, "live Store")
    check_map(map_ids(candidate, "candidate"), ids, "candidate")
    found += _rescale_lineage_errors(candidate, parent, parent.get("fingerprint"), len(ids))
    others = {key for info in (parent, candidate) for key in (info.get("provenance") or {})} - {"lineage", RESCALE_RECORD}
    moved = sorted(key for key in others if (parent.get("provenance") or {}).get(key)
                   != (candidate.get("provenance") or {}).get(key))
    if moved:
        found.append(f"the candidate's provenance {moved} differs from its parent's: an effect-scale correction "
                     "writes only its lineage step and its own record, and stands alone (ADR 0046 §10)")
    if found:
        raise CorrectionReviewRefused("; ".join(found))
    lines = rescale_lines(candidate, parent)
    found += rescale_record_errors(lines, accepted)
    found += _panel_release_errors(lines, candidate)
    unheld = sorted(set(accepted) - set(ids))
    if unheld:
        found.append(f"the accepted table names {unheld[:10]}, which the live Store does not hold")
    found += divided_erratum_errors(acceptance.erratum, [str(line["analysis_id"]) for line in lines
                                                         if line["basis"] == "divide_sd"])
    unsettled = set(acceptance.unsettled)
    if unsettled - set(ids) or unsettled & set(accepted):
        found.append(f"the erratum's unsettled Analyses {sorted(unsettled)[:10]} must be held by the Store and left "
                     "out of the table")
    if found:
        raise CorrectionReviewRefused("; ".join(found))
    return RescaleReview(candidate=candidate, identity=acceptance.candidate.identity(), map=ids,
                         infos={"parent": parent, "candidate": candidate},
                         lines={str(line["analysis_id"]): line for line in lines})


def _panel_release_errors(lines: Sequence[Mapping[str, Any]], candidate: Mapping[str, Any]) -> list[str]:
    """Each panel a `correct_sd` line names is the one the release records it was completed on
    (`provenance.completion`'s `ld_panel_id` and `ancestry`): the panel whose frequencies a build gives a study
    that reported none (engine ADR 0122 decision 28)."""
    completion = (candidate.get("provenance") or {}).get("completion") or {}
    recorded = {key: completion.get(key) for key in sorted(_PANEL_KEYS)}
    return [f"{line['analysis_id']}: its {FREQUENCY_PANEL} {dict(line[FREQUENCY_PANEL])} is not the panel the "
            f"release was completed on, {recorded}" for line in lines
            if FREQUENCY_PANEL in line and dict(line[FREQUENCY_PANEL]) != recorded]


def divided_erratum_errors(erratum: str, divided: Sequence[str]) -> list[str]:
    """Where the Release Erratum of a correction that divides by an SD the SEs imply (`divide_sd`) does not say so.

    It must call the new scale `DIVIDE_SD_WORDS`, and never the trait's own SD: the SD is the one a build that
    estimated it from these SEs would use (engine ADR 0122). A clause that denies it is the trait's own SD
    ("this is not the trait's own SD") is allowed.
    """
    if not divided:
        return []
    found: list[str] = []
    if DIVIDE_SD_WORDS.casefold() not in erratum.casefold():
        found.append(f"the erratum does not say the divide_sd Analyses {list(divided)[:10]} are now "
                     f"{DIVIDE_SD_WORDS!r}")
    if any(not _DENIED.search(_CLAUSE_END.split(erratum[:match.start()])[-1])
           for match in _TRAITS_OWN_SD.finditer(erratum)):
        found.append(f"the erratum calls the divide_sd Analyses' SD the trait's own: it is {DIVIDE_SD_WORDS!r}")
    return found


#: A release's own `analyses.tsv`: its header, and its rows by Analysis id (`publish_correction.physical_table`).
PhysicalTable = tuple[Sequence[str], Mapping[str, Mapping[str, str]]]


def rescale_row_errors(parent: PhysicalTable, candidate: PhysicalTable, review: RescaleReview) -> list[str]:
    """Where the rescaled release's `analyses.tsv` differs from its parent's other than as the engine's record says.

    The header is the parent's, with any scale column it lacked appended in the engine's order, and
    after them any effect label column where a line sets one, as the engine appends a column (engine
    `model.analyses.write_analysis_columns`). A rescaled row's scale columns, and its sample size
    and effect labels where its line records them, are the line's `to`, after a
    `from` that is the parent's; every other cell, and
    every cell of every other Analysis, is the parent's, and an appended column is blank there.
    """
    (parent_header, parent_rows), (header, rows) = parent, candidate
    labelled = any(EFFECT_LABEL_COLUMNS[0] in line["to"] for line in review.lines.values())
    written = (*EFFECT_SCALE_COLUMNS, *(EFFECT_LABEL_COLUMNS if labelled else ()))
    expected_header = [*parent_header, *(c for c in written if c not in parent_header)]
    if list(header) != expected_header:
        extra = [c for c in header if c not in expected_header]
        return [f"the candidate's analyses.tsv header is not its parent's with only the scale and effect label "
                f"columns the engine writes appended: it adds {extra or 'them in another order'} and lacks "
                f"{[c for c in expected_header if c not in header]}"]
    if sorted(rows) != sorted(review.map) or sorted(parent_rows) != sorted(review.map):
        return ["the analyses.tsv of the candidate or its parent does not hold the Analyses its Analysis map names"]
    found: list[str] = []
    for aid in review.map:
        before, after, line = parent_rows[aid], rows[aid], review.lines.get(aid)
        for column in header:
            held = before.get(column, "") or ""
            if line is not None and column in line["from"]:
                if held != line["from"][column]:
                    found.append(f"{aid}'s {column} is {held!r} in the parent, but the engine's record says it "
                                 f"was {line['from'][column]!r}")
                wanted = line["to"][column]
            else:
                wanted = held
            if (after.get(column, "") or "") != wanted:
                found.append(f"{aid}'s {column} is {after.get(column)!r} in the candidate, not {wanted!r}: an "
                             f"effect-scale correction changes only the scale columns, and the sample size and "
                             "effect labels where it records them, of the Analyses it names")
    return found


#: The completion state both releases of an effect-scale correction must report.
REFERENCE_COMPLETED: str = "reference_completed"

# -- what was written: the file inventory --------------------------------------------------------

#: A release's files: each path inside it, with its size and modification time (ns).
Inventory = Mapping[str, tuple[int, int]]


def inventory(store: Path) -> dict[str, tuple[int, int]]:
    """Every file and link of `store`, by `lstat` alone: no byte of a plane is read."""
    found: dict[str, tuple[int, int]] = {}
    for directory, dirs, files in os.walk(store):
        for name in (*files, *(d for d in dirs if os.path.islink(os.path.join(directory, d)))):
            path = os.path.join(directory, name)
            st = os.lstat(path)
            found[os.path.relpath(path, store).replace(os.sep, "/")] = (st.st_size, st.st_mtime_ns)
    return found


def rescale_writes(path: str) -> bool:
    """Whether `rescale-effects` may rewrite this file (engine `effect_rescale._metadata_files`, `SeArray.files`).

    Each manifest and `analyses.tsv`, the overview, each Indexed Variant Subset's attributes (which name the
    release), and the chunks of every SE array: `se`, a residual plane's `se_*`, or a `beta`.
    """
    parts = path.split("/")
    if "data.zarr" not in parts:
        return parts[-1] in ("manifest.json", "analyses.tsv") or path == "overview.html"
    inside = parts[parts.index("data.zarr") + 1:]
    if len(inside) == 3 and inside[0] == "indexed_subsets" and inside[2] == "zarr.json":
        return True
    return any(leaf == "c" and (array in ("se", "beta") or array.startswith("se_"))
               for array, leaf in zip(inside, inside[1:]))


def inventory_errors(parent: Inventory, candidate: Inventory) -> list[str]:
    """How the candidate's files differ from the live Store's other than as `rescale-effects` writes them.

    The engine copies the live release and rewrites only `rescale_writes` files; every other file keeps
    its size and time. A file the live Store holds and the candidate lacks (say, an Indexed Variant
    Subset added after the copy) would be lost by the publication, and refuses.
    """
    found: list[str] = []
    lacks = sorted(set(parent) - set(candidate))
    if lacks:
        found.append(f"the candidate lacks {len(lacks)} file(s) the live Store holds: {lacks[:10]}")
    added = sorted(f for f in set(candidate) - set(parent) if not rescale_writes(f))
    if added:
        found.append(f"the candidate adds {len(added)} file(s) rescale-effects never writes: {added[:10]}")
    changed = sorted(f for f in set(parent) & set(candidate) if parent[f] != candidate[f] and not rescale_writes(f))
    if changed:
        found.append(f"the candidate changes {len(changed)} files rescale-effects never writes: {changed[:10]}")
    return found


# -- what was written: the read-back -----------------------------------------------------------

_VALUES: tuple[str, ...] = ("z", "se", "beta", "eaf")
_NUMBERS: dict[Any, float] = {None: float("nan"), "Infinity": float("inf"), "-Infinity": float("-inf"),
                              "NaN": float("nan")}
#: The copies of the SE a read-back must reach, as the report names them.
PLANE, OVERFLOW, TOP_HITS = "the Dense plane", "the Overflow", "the Top-Hit tier"


def _subset_copy(name: str) -> str:
    return f"the Indexed Variant Subset {name}"


def _columns(rows: Any, where: str) -> dict[str, Any]:
    """One engine answer as columns: the cell's keys and its values, `null` and the infinities as floats."""
    # The registry reads a Store through the engine's commands (ADR 0023); this Python walk over their JSON stays.
    import numpy as np

    if not isinstance(rows, list):
        raise CorrectionReviewRefused(f"the read-back {where} did not answer a list of associations")
    try:
        columns = {key: np.fromiter((r[key] for r in rows), dtype=np.int64, count=len(rows))
                   for key in ("variant_index", "analysis_index")}
        for key in _VALUES:
            columns[key] = np.fromiter((_NUMBERS[v] if v is None or isinstance(v, str) else v
                                        for v in (r.get(key) for r in rows)), dtype=float, count=len(rows))
    except (KeyError, TypeError, ValueError) as exc:
        raise CorrectionReviewRefused(f"the read-back {where} answered an association the registry cannot read: "
                                      f"{exc!r}") from exc
    return columns


@dataclass
class _Compared:
    """What one comparison saw: the compared cells of each declared Analysis (by analysis_index), the compared
    cells of the others, and the problems."""

    declared: Any
    unchanged: int
    problems: list[str]
    #: How many associations the parent answered: whether the copy holds anything for what was asked.
    parent_rows: int = 0


def read_back_rtol(inventory: Inventory) -> float:
    """The read-back's bound for a release: RESIDUAL_READ_BACK_RTOL where it holds a residual SE plane."""
    residual = any(_RESIDUAL_COEFFICIENTS in Path(name).parts for name in inventory)
    return RESIDUAL_READ_BACK_RTOL if residual else READ_BACK_RTOL


def _compare(before: Mapping[str, Any], after: Mapping[str, Any], factor: Any, ids: Sequence[str],
             where: str, *, rtol: float = READ_BACK_RTOL) -> _Compared:
    """Hold one answer of the candidate to its parent's, every cell at once.

    A rescaled Analysis's Z and EAF are its parent's and its SE and beta its parent's times its factor,
    to `rtol` (`read_back_rtol`); every cell of every other Analysis is its parent's. Both must hold the
    same cells.
    """
    import numpy as np

    n = len(ids)
    empty = np.zeros(n, dtype=np.int64)
    for side, cols in (("parent", before), ("candidate", after)):
        index = cols["analysis_index"]
        if len(index) and (index.min() < 0 or index.max() >= n):
            return _Compared(empty, 0, [f"the read-back of {where} names an analysis_index outside the map "
                                        f"in the {side}'s answer"], len(before["analysis_index"]))
    order_b = np.lexsort((before["analysis_index"], before["variant_index"]))
    order_a = np.lexsort((after["analysis_index"], after["variant_index"]))
    keys_b = (before["variant_index"][order_b], before["analysis_index"][order_b])
    keys_a = (after["variant_index"][order_a], after["analysis_index"][order_a])
    if len(order_a) != len(order_b) or not (np.array_equal(keys_a[0], keys_b[0])
                                            and np.array_equal(keys_a[1], keys_b[1])):
        return _Compared(empty, 0, [f"the read-back of {where} returns {len(order_a)} associations from the "
                                    f"candidate and {len(order_b)} from its parent, not the same ones"], len(order_b))
    b = {k: before[k][order_b] for k in _VALUES}
    a = {k: after[k][order_a] for k in _VALUES}
    analysis = keys_a[1]
    f = factor[analysis]
    declared = ~np.isnan(f)

    def same(x: Any, y: Any) -> Any:
        return (x == y) | (np.isnan(x) & np.isnan(y))

    bad = ~same(b["z"], a["z"]) | ~same(b["eaf"], a["eaf"])
    for key in ("se", "beta"):
        old, new = b[key], a[key]
        want = old * np.where(declared, f, 1.0)
        with np.errstate(invalid="ignore"):
            close = np.abs(new - want) <= np.maximum(rtol * np.abs(want), 2.0 ** -24)
        scaled = same(want, new) | (np.isfinite(old) & np.isfinite(new) & close)
        bad |= np.where(declared, ~scaled, ~same(old, new))
    problems = []
    for i in np.flatnonzero(bad)[:10]:
        aid = ids[int(analysis[i])]
        said = ", ".join(f"{k} {a[k][i]!r} (parent {b[k][i]!r})" for k in _VALUES)
        problems.append(f"the read-back of {where}: {aid} at variant {int(keys_a[0][i])}: {said}"
                        + (f", factor {f[i]!r}" if declared[i] else ", unchanged Analysis"))
    if int(bad.sum()) > 10:
        problems.append(f"the read-back of {where}: and {int(bad.sum()) - 10} more cells")
    seen = np.isfinite(a["se"]) & ~bad
    return _Compared(np.bincount(analysis[seen & declared], minlength=n), int((seen & ~declared).sum()), problems,
                     len(order_b))


def _stream_compare(commands: Sequence[list[str]], factor: Any, ids: Sequence[str], where: str,
                    runner: Runner | None, *, rtol: float = READ_BACK_RTOL) -> _Compared:
    """`_compare` over two engine answers read as streams, both in step, READ_BACK_BATCH_ROWS at a time.

    Both releases answer the same question in the same order, so batch k of one holds the
    associations of batch k of the other; the registry never holds a whole answer.
    """
    import itertools

    import numpy as np

    from ogstores.store_info import stream_engine

    total = _Compared(np.zeros(len(ids), dtype=np.int64), 0, [], 0)
    try:
        with stream_engine(commands[0], runner) as before, stream_engine(commands[1], runner) as after:
            for old, new in itertools.zip_longest(_json_batches(before, READ_BACK_BATCH_ROWS, where),
                                                  _json_batches(after, READ_BACK_BATCH_ROWS, where)):
                if old is None or new is None:
                    total.problems.append(f"the read-back of {where}: the candidate and its parent answer "
                                          "different numbers of associations")
                    break
                part = _compare(_columns(old, where), _columns(new, where), factor, ids, where, rtol=rtol)
                total.declared = total.declared + part.declared
                total.unchanged += part.unchanged
                total.parent_rows += part.parent_rows
                total.problems += part.problems
                if len(total.problems) >= 10:
                    break
    except ValueError as exc:
        raise CorrectionReviewRefused(f"the read-back of {where} failed: {exc}") from exc
    return total


def _json_batches(stream: Any, size: int, where: str) -> Any:
    """The objects of the JSON list `stream` holds, `size` at a time, decoded as the text arrives."""
    decoder = json.JSONDecoder()
    buffer, at, opened, batch = "", 0, False, []

    def more() -> bool:
        nonlocal buffer, at
        chunk = stream.read(1 << 20)
        buffer, at = buffer[at:] + chunk, 0
        return bool(chunk)

    while True:
        while at < len(buffer) and buffer[at] in " \t\r\n,"[: 4 if not opened else 5]:
            at += 1
        if at == len(buffer):
            if not more():
                raise CorrectionReviewRefused(f"the read-back of {where}: the engine's answer ended before its list did")
            continue
        if not opened:
            if buffer[at] != "[":
                raise CorrectionReviewRefused(f"the read-back of {where}: the engine did not answer a list")
            opened, at = True, at + 1
            continue
        if buffer[at] == "]":
            break
        try:
            item, at = decoder.raw_decode(buffer, at)
        except json.JSONDecodeError:
            if not more():
                raise CorrectionReviewRefused(f"the read-back of {where}: the engine's answer is not JSON") from None
            continue
        batch.append(item)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def _bands(windows: Sequence[str]) -> list[tuple[str, int, int]]:
    """Each window as engine queries of at most READ_BACK_BAND_BP."""
    bands: list[tuple[str, int, int]] = []
    for window in windows:
        match = _WINDOW.match(window)
        if match is None:
            raise CorrectionReviewRefused(f"the read-back window {window!r} is not CHROM:START-END")
        chromosome, start, end = match.group(1), int(match.group(2)), int(match.group(3))
        while start <= end:
            stop = min(end, start + READ_BACK_BAND_BP - 1)
            bands.append((chromosome, start, stop))
            start = stop + 1
    return bands


def read_back(live: Path, staged: Path, review: RescaleReview, windows: Sequence[str], *,
              inventory: Inventory, runner: Runner | None = None) -> dict[str, Any]:
    """Ask both releases the same questions, and compare every cell they answer.

    Each stored copy of the SE the candidate holds is read (its `inventory` says which): the Dense
    plane and the Overflow through the engine's regional PheWAS of each band of the owner's
    `windows` (a Hybrid's Dense Component, asked the same, tells the plane's cells from the
    Overflow's); each 5e-8 Top-Hit tier, the Overflow's and the Dense Component's, for every
    rescaled Analysis, sliced by the tier's offsets (`_tier_columns`: the engine cannot be asked
    for one Analysis's top hits); and each Indexed Variant Subset through the engine's
    `query-analysis --indexed-subset` of one rescaled Analysis. Each answer is compared whole
    (`_compare`), then let go. Refused: any disagreeing cell; a copy the candidate holds with no
    compared cell of a rescaled Analysis; a rescaled Analysis with no compared cell anywhere; and,
    where there are other Analyses, no compared cell of one of them.
    """
    import numpy as np

    from ogstores.store_info import run_engine

    ids = list(review.map)
    position = {aid: i for i, aid in enumerate(ids)}
    factor = np.full(len(ids), np.nan)
    for aid, value in review.factors.items():
        factor[position[aid]] = value
    hybrid = "dense/manifest.json" in inventory
    rtol = read_back_rtol(inventory)

    def query(argv: list[str], where: str) -> dict[str, Any]:
        result = run_engine([*argv, "--format", "json"], runner)
        try:
            rows = json.loads(result.stdout) if result.returncode == 0 else None
        except json.JSONDecodeError:
            rows = None
        if rows is None:
            raise CorrectionReviewRefused(f"the read-back `{' '.join(argv)}` failed: "
                                          f"{(result.stderr or result.stdout).strip()[-500:]}")
        return _columns(rows, where)

    dense_ids: list[str] = []
    if hybrid:
        try:
            component = store_info(staged / "dense", runner, analysis_map=True)
        except (OSError, ValueError) as exc:
            raise CorrectionReviewRefused(f"`opengwasdb info` cannot read the candidate's Dense Component: {exc}") from exc
        dense_ids = map_ids(component, "candidate's Dense Component")

    def band(chromosome: str, start: int, end: int) -> dict[str, Any]:
        where = f"{chromosome}:{start}-{end}"
        args = [chromosome, str(start), str(end)]
        compared = _compare(query(["opengwasdb", "query-range-phewas", str(live), *args], where),
                            query(["opengwasdb", "query-range-phewas", str(staged), *args], where), factor, ids, where,
                            rtol=rtol)
        plane = compared.declared
        if hybrid:
            dense = query(["opengwasdb", "query-range-phewas", str(staged / "dense"), *args], where)
            seen = np.isfinite(dense["se"])
            rows = dense["analysis_index"][seen]
            if len(rows) and (rows.min() < 0 or rows.max() >= len(dense_ids)):
                raise CorrectionReviewRefused(f"the read-back of {where}: the Dense Component names an "
                                              "analysis_index outside its map")
            plane = np.zeros(len(ids), dtype=np.int64)
            for index, count in zip(*np.unique(rows, return_counts=True)):
                plane[position[dense_ids[int(index)]]] = count
            plane = np.where(np.isnan(factor), 0, np.minimum(plane, compared.declared))
        return {PLANE: plane, OVERFLOW: compared.declared - plane, "all": compared}

    checked: list[int] = []  # tier rows held to their associations, by tier (list.append is thread-safe)

    def copies_associations(written: dict[str, Any], tier: str, tier_ids: list[str], where: str) -> list[str]:
        """Each sampled tier row of the candidate against the association it copies (engine rule `top_hits.se`).

        Comparing each copy only with its predecessor lets the tier and the plane drift apart by up to
        the read-back's bound each; the engine writes the tier from the decoded plane, bit for bit, and holds it
        to 1e-6 relative. Up to READ_BACK_TIER_SAMPLE rows, spread over the rescaled Analyses' rows, are
        each found through a one-base regional PheWAS of the candidate.
        """
        n = len(written["se"])
        if not n:
            return []
        rows = np.unique(np.linspace(0, n - 1, min(n, READ_BACK_TIER_SAMPLE)).astype(np.int64))
        checked.append(len(rows))
        shared = written["variant_index"][rows]
        if tier.startswith("dense/"):
            shared = _dense_to_shared(staged)[shared]
        problems: list[str] = []
        for variant in np.unique(shared):
            chromosome, base = _variant_position(staged, int(variant))
            answer = query(["opengwasdb", "query-range-phewas", str(staged), chromosome, str(base), str(base)],
                           f"{where} at {chromosome}:{base}")
            found = {(int(v), int(a)): j for j, (v, a) in
                     enumerate(zip(answer["variant_index"], answer["analysis_index"]))}
            for r in rows[shared == variant]:
                aid = tier_ids[int(written["analysis_index"][r])]
                j = found.get((int(variant), position[aid]))
                se, beta = float(written["se"][r]), float(written["z"][r] * written["se"][r])
                if j is None:
                    problems.append(f"the read-back of {where}: {aid}'s tier row at variant {int(variant)} has no "
                                    "association in the candidate to copy")
                elif not (np.isclose(answer["se"][j], se, rtol=TIER_COPY_RTOL, atol=0.0, equal_nan=True)
                          and np.isclose(answer["beta"][j], beta, rtol=TIER_COPY_RTOL, atol=0.0, equal_nan=True)):
                    problems.append(f"the read-back of {where}: {aid}'s tier row at variant {int(variant)} does not copy "
                                    f"its association: SE {se!r} and beta {beta!r}, the association's "
                                    f"{float(answer['se'][j])!r} and {float(answer['beta'][j])!r}")
        return problems

    tasks: list[tuple[str, Any]] = [(f"band {b}", (lambda b=b: band(*b))) for b in _bands(windows)]
    tiers = sorted({f.split("/se/c/")[0] for f in inventory if _TOP_HIT_TIER.search(f)})
    rescaled = [position[aid] for aid in ids if aid in review.factors]
    dense_position = {aid: i for i, aid in enumerate(dense_ids)}
    for tier in tiers:
        # The Dense Component's tier is indexed by its own map, the Hybrid's (Overflow) tier by the Hybrid's.
        tier_ids = dense_ids if tier.startswith("dense/") else ids
        tier_factor = factor if tier_ids is ids else np.array([review.factors.get(aid, np.nan) for aid in tier_ids])
        indexes = list(rescaled) if tier_ids is ids else [dense_position[ids[i]] for i in rescaled
                                                                 if ids[i] in dense_position]

        def top_hits(tier: str = tier, tier_ids: list[str] = tier_ids, tier_factor: Any = tier_factor,
                     indexes: list[int] = indexes) -> dict[str, Any]:
            where = f"{', '.join(tier_ids[i] for i in indexes)} in {TOP_HITS} {tier}"
            written = _tier_columns(staged / tier, indexes, where)
            compared = _compare(_tier_columns(live / tier, indexes, where), written, tier_factor, tier_ids, where,
                                rtol=rtol)
            compared.problems += copies_associations(written, tier, tier_ids, where)
            counts = np.zeros(len(ids), dtype=np.int64)
            for i, count in enumerate(compared.declared):
                if count:
                    counts[position[tier_ids[i]]] = count
            compared.declared = counts
            # The parent's rows say whether this tier holds any hit of a rescaled Analysis.
            return {TOP_HITS: counts, "all": compared, "holds": {TOP_HITS: bool(compared.parent_rows)}}
        tasks.append((f"{TOP_HITS} {tier}", top_hits))
    notes: list[str] = []
    subsets = _subset_names(inventory)
    # An Indexed Variant Subset is the Dense Component's: read it for a rescaled Analysis the Component holds.
    chosen = next((aid for aid in ids if aid in review.factors and (not hybrid or aid in dense_position)), None)
    if chosen is None:
        subsets = []
    for name in subsets:
        def subset(name: str = name) -> dict[str, Any]:
            argv = [chosen, "--indexed-subset", name, "--format", "json"]
            where = f"{chosen} in {_subset_copy(name)}"
            compared = _stream_compare([["opengwasdb", "query-analysis", str(store), *argv] for store in (live, staged)],
                                       factor, ids, where, runner, rtol=rtol)
            return {_subset_copy(name): compared.declared, "all": compared,
                    "holds": {_subset_copy(name): bool(compared.parent_rows)}}
        tasks.append((_subset_copy(name), subset))

    # A copy is required only where it holds data of a rescaled Analysis: a Hybrid's Dense plane for the
    # Analyses its Dense Component maps, the Overflow where its per-Analysis offsets hold cells, a tier or
    # subset where the parent's own rows are found. No window can reach a cell a copy does not hold.
    holds = {PLANE: not hybrid or any(aid in dense_position for aid in review.factors)}
    if hybrid:
        holds[OVERFLOW] = _overflow_holds(live, inventory, [position[aid] for aid in review.factors])
    holds.update({_subset_copy(n): False for n in ([] if subsets else _subset_names(inventory))})
    copies: dict[str, Any] = {}
    per_analysis = np.zeros(len(ids), dtype=np.int64)
    unchanged = 0
    found: list[str] = []
    with ThreadPoolExecutor(max_workers=READ_BACK_WORKERS) as pool:
        for result in pool.map(lambda task: task[1](), tasks):
            compared = result.pop("all")
            for copy, held_here in result.pop("holds", {}).items():
                holds[copy] = holds.get(copy, False) or held_here
            found += compared.problems
            per_analysis += compared.declared
            unchanged += compared.unchanged
            for copy, counts in result.items():
                copies[copy] = copies.get(copy, 0) + int(np.asarray(counts).sum())
    if found:
        raise CorrectionReviewRefused("; ".join(found[:10]) + (f"; and {len(found) - 10} more" if len(found) > 10 else ""))
    if tiers:
        holds.setdefault(TOP_HITS, False)
    held = [copy for copy, held_here in holds.items() if held_here]
    for copy in held:
        if not copies.get(copy):
            found.append(f"the read-back saw no compared cell of a declared Analysis in {copy}: name read_back "
                         "windows that reach it")
    missing = [ids[i] for i in np.flatnonzero(~np.isnan(factor) & (per_analysis == 0))]
    if missing:
        found.append(f"the read-back saw no compared cell of the declared {missing[:10]}: name read_back windows "
                     "that hold their variants")
    if not unchanged and len(review.factors) < len(ids):
        found.append(f"the read-back of {list(windows)} saw no compared cell of an Analysis left as it was: name "
                     "read_back windows that hold their variants")
    if found:
        raise CorrectionReviewRefused("; ".join(found))
    return {"windows": list(windows), "copies": {copy: n for copy, n in copies.items() if n},
            "rescaled_cells": int(per_analysis.sum()),
            "unchanged_cells": unchanged, "rtol": rtol, "notes": notes,
            "held_none": [copy for copy, held_here in holds.items() if not held_here],
            "tier_rows_copying_their_association": sum(checked)}


def _subset_names(inventory: Inventory) -> list[str]:
    """The Indexed Variant Subsets a release holds, by the attributes file each keeps."""
    return sorted({f.split("/")[-2] for f in inventory if f.endswith("/zarr.json")
                   and "/indexed_subsets/" in f and len(f.split("/indexed_subsets/")[1].split("/")) == 2})


def _dense_to_shared(store: Path) -> Any:
    """A Hybrid Dense Component's variant rows on the shared variant axis (`dense/dense_to_shared.npy`)."""
    import numpy as np

    try:
        return np.load(store / "dense" / "dense_to_shared.npy", mmap_mode="r")
    except (OSError, ValueError) as exc:
        raise CorrectionReviewRefused(f"the read-back cannot read {store}/dense/dense_to_shared.npy: {exc}") from exc


def _variant_position(store: Path, variant: int) -> tuple[str, int]:
    """The chromosome and position of a shared variant row, from the release's position arrays."""
    import numpy as np

    try:
        positions = np.load(store / "variant_position.npy", mmap_mode="r")
        offsets = np.load(store / "variant_position_chromosome_offsets.npy")
        names = np.load(store / "variant_position_chromosomes.npy")
        chromosome = int(np.searchsorted(offsets, variant, side="right")) - 1
        return names[chromosome].decode("ascii"), int(positions[variant])
    except (OSError, ValueError, IndexError) as exc:
        raise CorrectionReviewRefused(f"the read-back cannot place variant {variant} of {store}: {exc}") from exc


def _overflow_holds(store: Path, inventory: Inventory, indexes: Sequence[int]) -> bool:
    """Whether a Hybrid's Overflow holds any cell of the Analyses at `indexes`, by its per-Analysis offsets.

    Read-only, one small array. A release without the array is taken to hold some, so the Overflow stays required.
    """
    import numpy as np
    import zarr

    if "data.zarr/ragged/offsets/zarr.json" not in inventory:
        return True
    try:
        offsets = np.asarray(zarr.open_array(str(store / "data.zarr/ragged/offsets"), mode="r")[:], dtype=np.int64)
        return any(offsets[i + 1] > offsets[i] for i in indexes)
    except (KeyError, IndexError, ValueError, OSError, TypeError) as exc:
        raise CorrectionReviewRefused(f"the read-back cannot read the Overflow's offsets at {store}: {exc!r}") from exc


#: A 5e-8 Top-Hit tier's SE chunks, at the root (a Dense Store's, or a Hybrid's Overflow's) or in a Dense Component.
_TOP_HIT_TIER = re.compile(r"^(dense/)?data\.zarr/top_hits/p_5e_08/se/c/")


def _tier_columns(group: Path, indexes: Sequence[int], where: str) -> dict[str, Any]:
    """The top hits of the Analyses at `indexes` in one tier, read by its `analysis_offsets`.

    `opengwasdb query-top-hits` answers every Analysis's hits in map order and cannot be asked for
    one (OGS-00011's 5e-8 tiers hold 31 million), so the tier's own arrays are sliced: at most a
    chunk or two of each array for each Analysis, read-only. A tier stores no beta.
    """
    import numpy as np
    import zarr

    try:
        root = zarr.open_group(str(group), mode="r")
        offsets = np.asarray(root["analysis_offsets"][:], dtype=np.int64)
        ranges = [(int(offsets[i]), int(offsets[i + 1])) for i in indexes]
        columns = {"variant_index": _read_ranges(root["variant_index"], ranges).astype(np.int64)}
        for key in ("z", "se"):
            columns[key] = _read_ranges(root[key], ranges).astype(float)
        total = sum(hi - lo for lo, hi in ranges)
        columns["eaf"] = _read_ranges(root["eaf"], ranges).astype(float) if "eaf" in root else np.full(total, np.nan)
    except (KeyError, IndexError, ValueError, OSError, TypeError) as exc:
        raise CorrectionReviewRefused(f"the read-back of {where} cannot read the tier at {group}: {exc!r}") from exc
    columns["analysis_index"] = np.repeat(np.asarray(indexes, dtype=np.int64),
                                          [hi - lo for lo, hi in ranges]).astype(np.int64)
    columns["beta"] = np.full(total, np.nan)
    return columns


def _read_ranges(array: Any, ranges: Sequence[tuple[int, int]]) -> Any:
    """The rows `ranges` select from a 1-D Zarr array, concatenated, reading each shard they touch once.

    Ranges of many Analyses share shards (on OGS-00011's Dense tier, up to 34 Analyses a shard), and a
    slice per range would fetch and decode the same shard again for each.
    """
    import numpy as np

    size = int((getattr(array, "shards", None) or array.chunks)[0])
    touched = sorted({k for lo, hi in ranges if hi > lo for k in range(lo // size, (hi - 1) // size + 1)})
    shards = {k: np.asarray(array[k * size: min((k + 1) * size, array.shape[0])]) for k in touched}
    pieces = []
    for lo, hi in ranges:
        for k in range(lo // size, (hi - 1) // size + 1) if hi > lo else ():
            start, stop = max(lo, k * size) - k * size, min(hi, (k + 1) * size) - k * size
            pieces.append(shards[k][start:stop])
    return np.concatenate(pieces) if pieces else np.zeros(0, dtype=array.dtype)


# -- the record a published rescale leaves, which later work reads ---------------------------------

#: The Validation Record's (and register record's) list of the effect-scale corrections the Store's
#: releases carry, oldest first. Every later publication carries it forward, as it carries `increments`.
EFFECT_SCALE_HISTORY: str = bundle_module.EFFECT_SCALE_HISTORY


def effect_scale_history(record: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
    """The accepted effect-scale corrections a Validation Record carries, oldest first."""
    entries = (record or {}).get(EFFECT_SCALE_HISTORY) if isinstance(record, Mapping) else None
    if entries is None:
        return []
    if not isinstance(entries, list) or not all(isinstance(e, Mapping) for e in entries):
        raise CorrectionReviewRefused(f"the Validation Record's {EFFECT_SCALE_HISTORY} is not a list of entries")
    return list(entries)


def rescaled_columns(record: Mapping[str, Any] | None) -> dict[str, dict[str, str]]:
    """Each rescaled Analysis's scale columns as the accepted corrections left them, the latest last."""
    columns: dict[str, dict[str, str]] = {}
    for entry in effect_scale_history(record):
        for item in entry.get("rescaled") or []:
            if isinstance(item, Mapping) and isinstance(item.get("to"), Mapping):
                columns.setdefault(str(item.get("analysis_id")), {}).update(
                    {str(k): str(v) for k, v in item["to"].items()})
    return columns


def history_entry(acceptance: RescaleAcceptance, review: RescaleReview) -> dict[str, Any]:
    """This correction's entry in EFFECT_SCALE_HISTORY."""
    return {"release_id": review.candidate.get("release_id"), "replaced_release_id": acceptance.parent.release_id,
            "table": {"path": acceptance.table_path, "sha256": acceptance.table_sha256},
            "rescaled": review.summary(), "erratum": acceptance.erratum, _UNSETTLED_KEY: list(acceptance.unsettled)}


def carried_exclusions(record: Mapping[str, Any] | None) -> tuple[UnrecordedExclusion, ...]:
    """The reviewed opt-outs of per-variant N the replaced release holds unrecorded, as its record accepted them.

    A correction carries them through, and `bundle_agreement` checks again that each still applies.
    """
    block = (record or {}).get("correction") if isinstance(record, Mapping) else None
    value = block.get(_UNRECORDED_KEY) if isinstance(block, Mapping) else None
    return _unrecorded(value or [], f"validation.yaml correction.{_UNRECORDED_KEY}")


def require_plain_rows(b: Bundle) -> None:
    """Refuse an effect-scale correction of a bundle whose `analyses.tsv` is zipped (ADR 0048).

    The marker hashes and replaces the file's own bytes; no Store that large has needed one yet.
    """
    if b.analyses_path.name.endswith(record_files.ZIPPED_SUFFIX):
        raise CorrectionReviewRefused(f"{b.analyses_path} is zipped: an effect-scale correction rewrites a plain table only")


def rescaled_bundle_text(b: Bundle, review: RescaleReview) -> tuple[bytes, bytes]:
    """The bundle's `analyses.tsv` bytes as they are, and with each rescaled Analysis's scale columns corrected.

    Only the scale columns the bundle carries, and the sample size and effect labels a line records,
    change; its header never does (a column only the engine writes, `original_sd_dispersion`, or that
    the bundle does not carry, the effect labels, stays the Store's and the Validation Record's). Each cell must be the parent's
    value (`from`), and becomes the corrected one (`to`), or already be the corrected one: rows
    written before a run that stopped short of its marker, or by hand. Any other value means the
    bundle does not describe the parent, and refuses. Every other byte is kept, each line's own
    ending (LF or CRLF) included: the marker binds these bytes and replay hashes the file's.
    """
    require_plain_rows(b)
    data = b.analyses_path.read_bytes()
    records = data.decode("utf-8").split("\n")
    endings = ["\r" if record.endswith("\r") else "" for record in records]
    records = [record[: len(record) - len(end)] for record, end in zip(records, endings)]
    header = records[0].split("\t")
    at = {column: header.index(column) for column in (*EFFECT_SCALE_COLUMNS, *N_COLUMNS, *EFFECT_LABEL_COLUMNS)
          if column in header}
    if "analysis_id" not in header:
        raise CorrectionReviewRefused(f"{b.analyses_path} has no analysis_id column")
    at_id = header.index("analysis_id")
    at_excluded = header.index("exclude_from_build") if "exclude_from_build" in header else None
    found: list[str] = []
    seen: set[str] = set()
    for number, record in enumerate(records[1:], 1):
        fields = record.split("\t")
        if len(fields) != len(header):
            continue
        aid = fields[at_id]
        line = review.lines.get(aid)
        if line is None or (at_excluded is not None and fields[at_excluded].strip().lower() in {"true", "1", "yes"}):
            continue
        seen.add(aid)
        for column, index in ((c, i) for c, i in at.items() if c in line["from"]):
            held, was, now = fields[index], line["from"][column], line["to"][column]
            if held == now:
                continue
            if held != was:
                found.append(f"{aid}'s {column} in analyses.tsv is {held!r}: neither its parent's {was!r} nor the "
                             f"corrected {now!r}, so the bundle does not describe the release it corrects")
            fields[index] = now
        records[number] = "\t".join(fields)
    missing = sorted(set(review.lines) - seen)
    if missing:
        found.append(f"analyses.tsv has no active row for the rescaled {missing[:10]}")
    if found:
        raise CorrectionReviewRefused("; ".join(found[:10]))
    return data, "\n".join(record + end for record, end in zip(records, endings)).encode("utf-8")


__all__ = [
    "ACCEPTANCE_SCHEMA", "Acceptance", "Agreement", "COPIED_COLUMNS", "DECIDED_COLUMN", "CorrectionReviewRefused", "File", "Link", "PhysicalRows", "Release",
    "Review", "SAMPLE_SIZE_EXCLUSION_COLUMN", "UnrecordedExclusion", "bundle_agreement", "bundle_errors", "registered_parent", "stores_n", "check_map", "drop_ids", "expected_map",
    "judge_findings", "load_acceptance", "manifest_ids", "map_ids", "proof_errors", "review", "DEFERRED",
    "EFFECT_SCALE_COLUMNS", "EFFECT_SCALE_CORRECTED", "EFFECT_SCALE_HISTORY", "RESCALE_ACCEPTANCE_SCHEMA",
    "Inventory", "RescaleAcceptance", "RescaleReview", "carried_exclusions", "effect_scale_history", "history_entry",
    "inventory", "inventory_errors", "read_back", "rescale_lines", "rescale_record_errors", "rescale_row_errors",
    "rescale_table", "rescale_writes", "rescaled_bundle_text", "rescaled_columns", "review_rescale",
    "DIVIDE_SD_METHOD", "DIVIDE_SD_WORDS", "IMPLIED_SD", "SOURCE_UNIT", "divided_erratum_errors",
    "CORRECT_SD_METHOD", "FREQUENCY_BANDS", "FREQUENCY_PANEL", "IMPLIED_ALL", "IMPLIED_AT", "IMPLIED_BY_FREQUENCY",
    "PANEL_SD_METHOD", "RESCALE_OPTIONAL_COLUMNS", "STORED_N_EVIDENCE", "TYPED_N",
    "ESTIMATED_SD_METHODS", "N_COLUMNS", "NUMERIC_ARGUMENT", "BEYOND_TOLERANCE", "FOLLOWS", "SAMPLE_SIZE",
    "SAMPLE_SIZE_EVIDENCE", "SD_TO_UNDO", "EFFECT_LABEL_COLUMNS", "SOURCE_UNITS", "UNKNOWN_COUNT",
    "RESIDUAL_READ_BACK_RTOL", "read_back_rtol",
]
