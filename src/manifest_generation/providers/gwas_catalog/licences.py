"""Refresh the GWAS Catalog licence table from the Catalog itself (#647).

    pixi run licences-refresh --work /data/opengwasdb/work/licences/<date>
    pixi run licences-refresh --work <dir> --from-store OGS-00024 --add ids.txt

It reads each study the table holds, and any it is asked to add, from the
Catalog's REST API (``terms_of_license``). A study whose terms send the reader
to a README has that README fetched from the file server beside its data. Then
it writes the table again (``resources/annotations/licences/gwas-catalog-ssf.tsv``,
`ogstores.licences`) and reports what changed (``<work>/changes.tsv``).

- **Resumable.** Every answer is kept under ``--work`` as it arrives, and a rerun
  with the same ``--work`` asks only for what is missing. The table is written
  only once every study has been read; until then nothing in git changes.
- **Gentle.** One request at a time, ``--delay`` seconds apart on the API and
  ``--file-delay`` on the file server, which refuses frequent requests. A refused
  or failed request waits longer each time (and as long as ``Retry-After`` asks).
- **Nothing decided that the evidence does not say.** CC0 and the EMBL-EBI
  Terms of Use are read from the API's own value. A README is never classified
  here: a study keeps its reviewed licence while its README's sha256 is the one
  reviewed, and becomes ``unreviewed`` (commercial use ``unclear``) when it is
  new or changed. A study the Catalog no longer lists (HTTP 404) becomes
  ``not-listed``, ``unclear``, and is reported as vanished.

The README texts stay under ``--work``: the evidence, not git.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from manifest_generation import REPO_ROOT
from ogstores import licences

#: The collection this command refreshes, and its table.
COLLECTION: str = "gwas-catalog-ssf"
DEFAULT_TABLE: Path = licences.directory(REPO_ROOT) / f"{COLLECTION}.tsv"

API: str = "https://www.ebi.ac.uk/gwas/rest/api/v2/studies/{study}"
#: A generic client name: no person or project in a request (the file server's logs are public to EBI).
USER_AGENT: str = "opengwasdb-licence-refresh/1"
STUDY_ID = re.compile(r"^GCST\d+$")

CC0 = re.compile(r"creativecommons\.org/publicdomain/zero/1\.0", re.IGNORECASE)
EBI_TERMS = re.compile(r"ebi\.ac\.uk/about/terms-of-use", re.IGNORECASE)
#: Files beside the data that may hold its licence.
EVIDENCE_FILE = re.compile(r"readme|licen[cs]e|terms", re.IGNORECASE)

CHANGES_COLUMNS: tuple[str, ...] = ("analysis_id", "change", "before", "after", "detail")


class RefreshError(RuntimeError):
    pass


#: ``get(url) -> (status, body, headers)``; a network failure raises ``OSError``.
Getter = Callable[[str], tuple[int, bytes, Mapping[str, str]]]


def http_get(url: str) -> tuple[int, bytes, Mapping[str, str]]:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json, */*"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, b"", dict(exc.headers or {})


@dataclass
class Polite:
    """One request at a time, ``delay`` apart, backing off on refusals and failures."""

    get: Getter
    delay: float
    tries: int
    sleep: Callable[[float], None] = time.sleep
    _asked: bool = False

    def __call__(self, url: str) -> tuple[int, bytes] | None:
        """``(200 or 404, body)``, or ``None`` once every try has failed."""
        wait = max(self.delay, 1.0) * 5
        for attempt in range(self.tries):
            if self._asked:
                self.sleep(self.delay)
            self._asked = True
            try:
                status, body, headers = self.get(url)
            except OSError:
                status, body, headers = 0, b"", {}
            if status in (200, 404):
                return status, body
            retry_after = str(headers.get("Retry-After") or "")
            pause = float(retry_after) if retry_after.isdigit() else wait * (2 ** attempt)
            if attempt + 1 < self.tries:
                self.sleep(min(pause, 600.0))
        return None


# -- the work directory: every answer, kept as it arrives ------------------------------------

def _api_path(work: Path, study: str) -> Path:
    return work / "api" / f"{study}.json"


def _evidence_dir(work: Path, study: str) -> Path:
    return work / "readme" / study


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    partial.write_bytes(data)
    partial.replace(path)


def read_api(work: Path, study: str, fetch: Polite) -> dict | None:
    """The study's API answer, from ``work`` or the API; ``None`` when it could not be read."""
    path = _api_path(work, study)
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    got = fetch(API.format(study=study))
    if got is None:
        return None
    status, body = got
    answer: dict = {"status": status, "terms_of_license": "", "full_summary_stats": ""}
    if status == 200:
        try:
            document = json.loads(body)
        except ValueError:
            return None
        answer["terms_of_license"] = str(document.get("terms_of_license") or "")
        answer["full_summary_stats"] = str(document.get("full_summary_stats") or "")
    _write_atomic(path, json.dumps(answer, sort_keys=True).encode("utf-8"))
    return answer


def _https(url: str) -> str:
    return re.sub(r"^http://", "https://", url.strip()).rstrip("/") + "/"


def read_evidence(work: Path, study: str, directory_url: str, fetch: Polite) -> list[tuple[str, str]] | None:
    """``[(url, sha256)]`` of each licence-bearing file beside the study's data, fetched once into ``work``.

    ``[]`` when the directory holds none; ``None`` when it could not be read.
    """
    folder = _evidence_dir(work, study)
    done = folder / "files.json"
    if done.is_file():
        return [tuple(item) for item in json.loads(done.read_text(encoding="utf-8"))]
    if not directory_url:
        names: list[str] = []
        base = ""
    else:
        base = _https(directory_url)
        got = fetch(base)
        if got is None:
            return None
        listing = got[1].decode("utf-8", "replace") if got[0] == 200 else ""
        names = sorted({n for n in re.findall(r'href="([^"?/][^"]*)"', listing) if EVIDENCE_FILE.search(n)})
    found: list[tuple[str, str]] = []
    for name in names:
        got = fetch(base + name)
        if got is None:
            return None
        if got[0] != 200:
            continue
        _write_atomic(folder / Path(name).name, got[1])
        found.append((base + name, hashlib.sha256(got[1]).hexdigest()))
    _write_atomic(done, json.dumps(found).encode("utf-8"))
    return found


# -- one study's row ----------------------------------------------------------------------------

def classify(study: str, answer: Mapping, evidence: Sequence[tuple[str, str]] | None,
             previous: licences.StudyLicence | None, terms: Mapping[str, licences.Terms],
             today: str) -> licences.StudyLicence:
    """The study's row as read today. A row whose licence and evidence did not change keeps its note."""
    api = API.format(study=study)

    def row(licence: str, url: str, read_from: str, evidence_sha256: str, note: str) -> licences.StudyLicence:
        known = terms[licence]
        if previous is not None and previous.licence == licence and previous.evidence_sha256 == evidence_sha256:
            url, note = previous.licence_url, previous.note
        return licences.StudyLicence(
            analysis_id=study, licence=licence, licence_url=url, read_from=read_from, read_on=today,
            commercial_use=known.commercial_use, derivatives=known.derivatives,
            evidence_sha256=evidence_sha256, note=note)

    if answer["status"] == 404:
        was = (f"; it was {previous.licence} when read on {previous.read_on}"
               if previous is not None and previous.licence != "not-listed" else "")
        return row("not-listed", "", api, "", f"The GWAS Catalog no longer lists the study (HTTP 404){was}")
    value = answer["terms_of_license"]
    if CC0.search(value):
        return row("CC0-1.0", value, api, "", "")
    if EBI_TERMS.search(value):
        return row("EMBL-EBI-Terms-of-Use", value, api, "", "")
    if not evidence:
        return row("unreviewed", "", api, "",
                   f"terms_of_license is {value!r} and no licence file was found beside the data")
    url, digest = evidence[0]
    if previous is not None and previous.evidence_sha256 == digest and previous.licence != "unreviewed":
        return row(previous.licence, previous.licence_url, url, digest, previous.note)
    seen = "changed since it was reviewed" if previous is not None and previous.evidence_sha256 else "not reviewed"
    return row("unreviewed", url, url, digest, f"terms_of_license is {value!r}; the README is {seen}")


@dataclass(frozen=True)
class Change:
    analysis_id: str
    change: str
    before: str
    after: str
    detail: str


def changes(before: Mapping[str, licences.StudyLicence], after: Mapping[str, licences.StudyLicence],
            unread: Iterable[str]) -> list[Change]:
    """What differs, study by study, besides the date it was read."""
    found = [Change(s, "unread", before[s].licence if s in before else "", "", "could not be read; rerun to resume")
             for s in sorted(unread)]
    for study in sorted(after):
        new, old = after[study], before.get(study)
        if old is None:
            found.append(Change(study, "added", "", new.licence, new.note))
        elif new.licence == "not-listed" and old.licence != "not-listed":
            found.append(Change(study, "vanished", old.licence, new.licence, new.note))
        elif old.licence == "not-listed" and new.licence != "not-listed":
            found.append(Change(study, "reappeared", old.licence, new.licence, new.note))
        elif new.licence != old.licence:
            found.append(Change(study, "licence", old.licence, new.licence, new.note))
        elif new.evidence_sha256 != old.evidence_sha256:
            found.append(Change(study, "evidence", old.licence, new.licence, "the README's sha256 changed"))
    return found


def store_study_ids(registry: Path, store_id: str) -> list[str]:
    """The GWAS Catalog studies a Store's Release Bundle admits, by source id."""
    from ogstores import bundle as release_bundle
    from opengwasdb.model import analyses as opengwasdb_analyses

    loaded = release_bundle.load(store_id, registry_root=registry)
    admitted, _ = release_bundle.partition_membership(opengwasdb_analyses.read_analyses(loaded.analyses_path))
    ids = {((r.get("source_analysis_id") or "").strip() or (r.get("analysis_id") or "").strip()) for r in admitted}
    return sorted(i for i in ids if STUDY_ID.match(i))


def read_ids(path: Path) -> list[str]:
    """Study ids, one per line, or a TSV's ``analysis_id`` column."""
    lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if lines and "\t" in lines[0] and "analysis_id" in lines[0].split("\t"):
        return [r["analysis_id"].strip() for r in csv.DictReader(lines, delimiter="\t") if r["analysis_id"].strip()]
    return lines


def refresh(table: Path, work: Path, *, add: Iterable[str] = (), api: Polite, files: Polite,
            today: str, dry_run: bool = False, log: Callable[[str], None] = lambda _: None,
            ) -> tuple[list[Change], bool]:
    """Read every study, write ``<work>/changes.tsv``, and the table when all were read.

    Returns the changes and whether the table was (or, with ``dry_run``, would be) written.
    """
    terms = licences.read_terms(table.parent / licences.TERMS_FILE)
    before = licences.read_study_table(table, terms) if table.exists() else {}
    wanted = sorted(set(before) | set(add))
    bad = [s for s in wanted if not STUDY_ID.match(s)]
    if bad:
        raise RefreshError(f"not GWAS Catalog study ids: {bad[:10]}")
    after: dict[str, licences.StudyLicence] = {}
    unread: list[str] = []
    for number, study in enumerate(wanted, 1):
        answer = read_api(work, study, api)
        evidence = None
        if answer is not None and answer["status"] == 200 and not (
                CC0.search(answer["terms_of_license"]) or EBI_TERMS.search(answer["terms_of_license"])):
            evidence = read_evidence(work, study, answer["full_summary_stats"], files)
            if evidence is None:
                answer = None
        if answer is None:
            unread.append(study)
            continue
        after[study] = classify(study, answer, evidence, before.get(study), terms, today)
        if number % 200 == 0:
            log(f"{number}/{len(wanted)} read")
    found = changes(before, after, unread)
    work.mkdir(parents=True, exist_ok=True)
    with (work / "changes.tsv").open("w", encoding="utf-8", newline="") as out:
        writer = csv.writer(out, delimiter="\t", lineterminator="\n")
        writer.writerow(CHANGES_COLUMNS)
        writer.writerows([c.analysis_id, c.change, c.before, c.after, c.detail] for c in found)
    complete = not unread
    if complete and not dry_run:
        licences.write_study_table(table, after.values())
    return found, complete


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="licences-refresh", description=__doc__.split("\n\n")[0])
    parser.add_argument("--work", type=Path, required=True,
                        help="where answers and READMEs are kept; rerun with the same one to resume")
    parser.add_argument("--table", type=Path, default=DEFAULT_TABLE)
    parser.add_argument("--add", type=Path, action="append", default=[],
                        help="study ids to add: one per line, or a TSV with an analysis_id column")
    parser.add_argument("--from-store", action="append", default=[], metavar="STORE_ID",
                        help="add the GWAS Catalog studies this Store's Release Bundle admits")
    parser.add_argument("--registry", type=Path, default=REPO_ROOT / "stores")
    parser.add_argument("--delay", type=float, default=1.0, help="seconds between API requests")
    parser.add_argument("--file-delay", type=float, default=12.0, help="seconds between file-server requests")
    parser.add_argument("--today", default=date.today().isoformat(), help="the read_on date written")
    parser.add_argument("--dry-run", action="store_true", help="report the changes; leave the table as it is")
    args = parser.parse_args(argv)
    add: list[str] = []
    for path in args.add:
        add += read_ids(path)
    for store_id in args.from_store:
        add += store_study_ids(args.registry, store_id)
    log = lambda message: print(message, file=sys.stderr, flush=True)  # noqa: E731
    try:
        found, complete = refresh(
            args.table, args.work, add=add, today=args.today, dry_run=args.dry_run, log=log,
            api=Polite(http_get, args.delay, tries=6), files=Polite(http_get, args.file_delay, tries=8))
    except (RefreshError, licences.LicenceTableError) as exc:
        print(f"licences-refresh: {exc}", file=sys.stderr)
        return 1
    counts: dict[str, int] = {}
    for change in found:
        counts[change.change] = counts.get(change.change, 0) + 1
        print("\t".join((change.analysis_id, change.change, change.before, change.after, change.detail)))
    summary = ", ".join(f"{n} {kind}" for kind, n in sorted(counts.items())) or "no changes"
    print(f"licences-refresh: {summary}; report in {args.work / 'changes.tsv'}", file=sys.stderr)
    if not complete:
        print(f"licences-refresh: {counts.get('unread', 0)} studies not read; the table is unchanged. "
              f"Rerun with --work {args.work} to resume", file=sys.stderr)
        return 3
    if not args.dry_run:
        print(f"licences-refresh: wrote {args.table}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
