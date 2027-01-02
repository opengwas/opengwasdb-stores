#!/usr/bin/env python3
"""Each study's licence (#647): the tables, their refresh, and what a commercial-safe Store leaves out.

`ogstores.licences` reads the tables under `resources/annotations/licences/`;
`manifest_generation.providers.gwas_catalog.licences` refreshes the GWAS
Catalog's from the Catalog, here through a fake server; and
`python3 -m ogstores.licences` lists what a commercial-safe copy of each Store
would leave out. Generation's use is in `tests/phase-b-candidate`, the
Analysis Catalog's in `tests/catalog`.

Run from the repository root:
    python3 tests/licences/test_licences.py
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

import yaml

from manifest_generation.providers.gwas_catalog import licences as refresh_module
from manifest_generation.release_config import load_release_config
from manifest_generation.source_inventory import read_inventory
from ogstores import licences, paths

COMMITTED = licences.directory(paths.REPO_ROOT)
TERMS_TEXT = (COMMITTED / licences.TERMS_FILE).read_text(encoding="utf-8")
BLANKET = "EBI GWAS Catalog terms of use"
CC0 = "https://creativecommons.org/publicdomain/zero/1.0/"
EBI = "https://www.ebi.ac.uk/about/terms-of-use/"


def study_row(study: str, licence: str, commercial: str, share_adaptations: str, **extra: str) -> licences.StudyLicence:
    fields = dict(analysis_id=study, licence=licence, licence_url="", read_from="fixture", read_on="2026-12-27",
                  commercial_use=commercial, share_adaptations=share_adaptations, evidence_sha256="", note="")
    fields.update(extra)
    return licences.StudyLicence(**fields)


def write_tables(root: Path, rows: list[licences.StudyLicence], *, collection: str = "gwas-catalog-ssf",
                 blanket: str = BLANKET) -> Path:
    """A licence directory under `root` (a repository root): the committed terms, and `rows`."""
    folder = licences.directory(root)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / licences.TERMS_FILE).write_text(TERMS_TEXT, encoding="utf-8")
    (folder / licences.COLLECTIONS_FILE).write_text(
        f"source_collection_id\tblanket_license\tnote\n{collection}\t{blanket}\tfixture\n", encoding="utf-8")
    licences.write_study_table(folder / f"{collection}.tsv", rows)
    return folder


class CommittedTablesTest(unittest.TestCase):
    """The tables committed for #647 are the read of 28 December 2026, and every row reads."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tables = licences.load(COMMITTED)

    def counts(self, collection: str) -> Counter:
        """The collection's own table, before any author's deposit takes a row's place."""
        rows = licences.read_study_table(COMMITTED / f"{collection}.tsv", self.tables.terms)
        return Counter((row.licence, row.commercial_use) for row in rows.values())

    def test_the_gwas_catalog_table_is_the_reads_of_28_and_30_december_and_1_and_2_january(self) -> None:
        self.assertEqual(self.counts("gwas-catalog-ssf"), Counter({
            ("CC0-1.0", "yes"): 5153, ("EMBL-EBI-Terms-of-Use", "unclear"): 10675,
            ("CORECT-academic", "no"): 7, ("CC-BY-NC-ND-4.0", "no"): 2, ("not-stated", "unclear"): 1,
            ("not-listed", "unclear"): 23,
        }))

    def test_the_legacy_studies_rest_on_the_owners_permission(self) -> None:
        for collection, studies in (("opengwas-ieu-ab", 393), ("opengwas-legacy-eas", 51)):
            self.assertEqual(self.counts(collection), Counter({("OpenGWAS-owner-permission", "unclear"): studies}))
        permission = self.tables.terms["OpenGWAS-owner-permission"]
        self.assertIn("issuecomment-8130376157", permission.url)
        self.assertIn("may be redistributed", permission.quote)

    def test_the_author_deposits_are_the_168_checked_and_each_names_its_deposit(self) -> None:
        deposits = licences.read_study_table(COMMITTED / licences.DEPOSITS_FILE, self.tables.terms)
        self.assertEqual(Counter(row.licence for row in deposits.values()),
                         Counter({"CC-BY-4.0": 161, "CC0-1.0": 4, "CC-BY-NC-SA-4.0": 3}))
        for study, row in deposits.items():
            self.assertTrue(row.read_from.startswith("https://doi.org/10."), study)
            self.assertIn("Same data as", row.note, study)
            self.assertEqual(self.tables.study(study), row)
        self.assertEqual(self.tables.replaced.keys(), deposits.keys())
        # Its page and its README disagree, and the other could not be compared: neither is settled.
        for study in ("ieu-a-1012", "GCST90006934"):
            self.assertNotIn(study, deposits)
            self.assertEqual(self.tables.study(study).commercial_use, "unclear")

    def test_each_release_config_names_its_table_and_every_study_it_can_take_has_a_row(self) -> None:
        """A full generation takes every ready study, so each needs a row (#647)."""
        for config, collection in (
            ("gwas-catalog-eur-hybrid/release-eur-hybrid-full.yaml", "gwas-catalog-ssf"),
            ("opengwas-legacy-eur-hybrid/release-legacy-eur-hybrid.yaml", "opengwas-ieu-ab"),
            ("gwas-catalog-eas-hybrid/release-eas-hybrid-full.yaml", "gwas-catalog-ssf"),
            ("opengwas-legacy-eas-hybrid/release-legacy-eas-hybrid.yaml", "opengwas-legacy-eas"),
        ):
            with self.subTest(config=config):
                base = load_release_config(paths.REPO_ROOT / "resources" / "generators" / config, paths.REPO_ROOT)
                self.assertEqual(base.licences_path, COMMITTED / f"{collection}.tsv")
                ready = [row.analysis_id for row in read_inventory(base.inventory_path) if row.ready]
                missing = [study for study in ready if self.tables.studies.get(study, ("",))[0] != collection]
                self.assertEqual((len(ready) > 0, missing[:10], len(missing)), (True, [], 0))

    def test_a_licence_that_defers_to_the_data_owner_is_unclear_not_yes(self) -> None:
        ebi = self.tables.terms["EMBL-EBI-Terms-of-Use"]
        self.assertEqual((ebi.commercial_use, ebi.share_adaptations), ("unclear", "unclear"))
        self.assertIn("other than those provided by the original data owners", ebi.quote)

    def test_the_adaptations_column_is_permission_to_share_them_and_cites_its_clause(self) -> None:
        """CC BY-NC-ND 4.0 allows private adaptations and forbids sharing them (§2(a)(1)(B))."""
        self.assertIn("share_adaptations", licences.TERMS_COLUMNS)
        self.assertNotIn("derivatives", licences.TERMS_COLUMNS + licences.STUDY_COLUMNS)
        nd = self.tables.terms["CC-BY-NC-ND-4.0"]
        self.assertEqual(nd.share_adaptations, "no")
        self.assertIn("legalcode.en#s2a1", nd.quote)
        self.assertIn("produce and reproduce, but not Share, Adapted Material for NonCommercial purposes only", nd.quote)
        self.assertIn("Share Adapted Material for NonCommercial purposes only",
                      self.tables.terms["CORECT-academic"].quote)
        self.assertIn("**`share_adaptations`**", (COMMITTED / "README.md").read_text(encoding="utf-8"))

    def test_every_readme_licence_keeps_its_evidence_checksum_and_quote(self) -> None:
        for study in ("GCST012876", "GCST90129505", "GCST90255676", "GCST90255677", "GCST90278455"):
            row = self.tables.study(study)
            self.assertRegex(row.evidence_sha256, r"^[0-9a-f]{64}$", study)
            self.assertTrue(row.read_from.endswith("/README.txt"), study)
            self.assertTrue(row.note, study)
        self.assertEqual(self.tables.study("GCST90255677").licence, "not-stated")


class TableContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="licences_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_row_that_disagrees_with_its_licences_terms_is_refused(self) -> None:
        folder = write_tables(self.tmp, [study_row("GCST1", "EMBL-EBI-Terms-of-Use", "yes", "unclear")])
        with self.assertRaisesRegex(licences.LicenceTableError, "GCST1's commercial_use is 'yes'"):
            licences.load(folder)

    def test_a_licence_terms_does_not_name_is_refused(self) -> None:
        folder = write_tables(self.tmp, [study_row("GCST1", "MIT", "yes", "yes")])
        with self.assertRaisesRegex(licences.LicenceTableError, "not in terms.tsv"):
            licences.load(folder)

    def test_a_study_in_two_collections_and_a_stray_table_are_refused(self) -> None:
        folder = write_tables(self.tmp, [study_row("GCST1", "CC0-1.0", "yes", "yes")])
        (folder / "stray.tsv").write_text("x\n", encoding="utf-8")
        with self.assertRaisesRegex(licences.LicenceTableError, "not named in collections.tsv"):
            licences.load(folder)
        (folder / "stray.tsv").unlink()
        with (folder / licences.COLLECTIONS_FILE).open("a", encoding="utf-8") as out:
            out.write("other\t\tfixture\n")
        licences.write_study_table(folder / "other.tsv", [study_row("GCST1", "CC0-1.0", "yes", "yes")])
        with self.assertRaisesRegex(licences.LicenceTableError, "in both"):
            licences.load(folder)

    def test_resolve_says_where_the_licence_came_from(self) -> None:
        tables = licences.load(write_tables(self.tmp, [
            study_row("GCST1", "CC0-1.0", "yes", "yes"), study_row("GCST2", "CORECT-academic", "no", "yes"),
        ]))
        self.assertEqual(tables.resolve(BLANKET, "GCST1"), licences.Resolved("CC0-1.0", "yes", "licence_table"))
        self.assertEqual(tables.resolve("", "GCST1"), licences.Resolved("CC0-1.0", "yes", "licence_table"))
        self.assertEqual(tables.resolve("CORECT-academic", "GCST2"),
                         licences.Resolved("CORECT-academic", "no", "analyses.tsv"))
        # A cell the table does not describe is shown as it is, with no commercial use.
        self.assertEqual(tables.resolve("Bespoke terms", "GCST2"), licences.Resolved("Bespoke terms", None, "analyses.tsv"))
        self.assertEqual(tables.resolve(BLANKET, "GCST9"), licences.Resolved(BLANKET, None, "analyses.tsv"))
        self.assertEqual(tables.resolve(None, "GCST9"), licences.Resolved(None, None, None))

    def test_an_authors_deposit_takes_the_place_of_the_collections_row(self) -> None:
        folder = write_tables(self.tmp, [
            study_row("GCST1", "EMBL-EBI-Terms-of-Use", "unclear", "unclear"),
            study_row("GCST2", "EMBL-EBI-Terms-of-Use", "unclear", "unclear"),
        ])
        table = folder / "gwas-catalog-ssf.tsv"
        self.assertEqual(licences.licence_for(table, "GCST1").licence, "EMBL-EBI-Terms-of-Use")
        licences.write_study_table(folder / licences.DEPOSITS_FILE, [study_row("GCST1", "CC-BY-4.0", "yes", "yes")])
        tables = licences.load(folder)
        self.assertIn(folder / licences.DEPOSITS_FILE, tables.files)
        self.assertEqual(licences.licence_for(table, "GCST1").licence, "CC-BY-4.0")
        self.assertEqual(licences.licence_for(table, "GCST2").licence, "EMBL-EBI-Terms-of-Use")
        shown = licences.Resolved("CC-BY-4.0", "yes", "licence_table")
        self.assertEqual(tables.resolve(BLANKET, "GCST1"), shown)
        # A row published with the collection's licence, before the deposit was read.
        self.assertEqual(tables.resolve("EMBL-EBI-Terms-of-Use", "GCST1"), shown)
        self.assertEqual(tables.resolve("CC-BY-4.0", "GCST1"), licences.Resolved("CC-BY-4.0", "yes", "analyses.tsv"))
        self.assertEqual(tables.resolve("Bespoke terms", "GCST1"),
                         licences.Resolved("Bespoke terms", None, "analyses.tsv"))
        self.assertEqual(tables.resolve("EMBL-EBI-Terms-of-Use", "GCST2"),
                         licences.Resolved("EMBL-EBI-Terms-of-Use", "unclear", "analyses.tsv"))
        self.assertIsNone(licences.replacement_refusal(tables, "GCST1", BLANKET, "CC-BY-4.0"))
        self.assertIn(licences.DEPOSITS_FILE,
                      licences.replacement_refusal(tables, "GCST1", BLANKET, "EMBL-EBI-Terms-of-Use"))

    def test_a_deposit_for_a_study_no_collection_has_is_refused(self) -> None:
        folder = write_tables(self.tmp, [study_row("GCST1", "CC0-1.0", "yes", "yes")])
        licences.write_study_table(folder / licences.DEPOSITS_FILE, [study_row("GCST9", "CC-BY-4.0", "yes", "yes")])
        with self.assertRaisesRegex(licences.LicenceTableError, "GCST9 has no row in any collection's table"):
            licences.load(folder)
        self.assertIsNone(licences.licence_for(folder / "gwas-catalog-ssf.tsv", "GCST9"))

    def test_no_directory_or_an_empty_table_is_an_error_naming_it(self) -> None:
        """No tables must never read as no licence (#647): the rehearsal's emit read a staging folder's."""
        with self.assertRaisesRegex(licences.LicenceTableError, f"{self.tmp / 'absent'}: there are no licence tables"):
            licences.load(self.tmp / "absent")


class FakeServer:
    """The Catalog's API and file server, answering from dicts, and counting what was asked."""

    def __init__(self) -> None:
        self.studies: dict[str, dict | None] = {}
        self.files: dict[str, bytes] = {}
        self.failing: set[str] = set()
        #: url -> (status, body, headers): an answer that is not the study service's own.
        self.answers: dict[str, tuple[int, bytes, dict]] = {}
        self.asked: list[str] = []

    def get(self, url: str):
        self.asked.append(url)
        if url in self.failing:
            return 503, b"", {"Retry-After": "2"}
        if url in self.answers:
            return self.answers[url]
        if url.startswith("https://www.ebi.ac.uk/gwas/rest/api/v2/studies/"):
            accession = url.rsplit("/", 1)[1]
            study = self.studies.get(accession)
            if study is None:
                return 404, json.dumps({"errorCode": 404, "error": "Not Found", "errorMessage":
                                        f"Studies with Accession Id: {accession} not found"}).encode(), {}
            return 200, json.dumps({"accession_id": accession, **study}).encode(), {}
        if url in self.files:
            return 200, self.files[url], {}
        return 404, b"<html>Not Found</html>", {}


def directory(study: str) -> str:
    return f"http://ftp.ebi.ac.uk/pub/databases/gwas/summary_statistics/GCST1-GCST1000/{study}"


class RefreshTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="licences_refresh_"))
        self.server = FakeServer()
        self.sleeps: list[float] = []
        self.readme = b"Use will be subject to the ACADEMIC LICENSE.\n"
        base = directory("GCST3").replace("http://", "https://") + "/"
        self.server.files[base] = b'<a href="README.txt">README.txt</a> <a href="GCST3.tsv.gz">x</a>'
        self.server.files[base + "README.txt"] = self.readme
        self.server.studies = {
            "GCST1": {"terms_of_license": CC0, "full_summary_stats": directory("GCST1")},
            "GCST2": {"terms_of_license": EBI, "full_summary_stats": directory("GCST2")},
            "GCST3": {"terms_of_license": "Please Refer to ReadMe File", "full_summary_stats": directory("GCST3")},
        }
        reviewed = study_row("GCST3", "CORECT-academic", "no", "yes", note="reviewed (fixture)",
                             evidence_sha256=refresh_module.hashlib.sha256(self.readme).hexdigest())
        self.folder = write_tables(self.tmp, [
            study_row("GCST1", "CC0-1.0", "yes", "yes"), study_row("GCST2", "EMBL-EBI-Terms-of-Use", "unclear", "unclear"),
            reviewed, study_row("GCST4", "CC0-1.0", "yes", "yes"),
        ])
        self.table = self.folder / "gwas-catalog-ssf.tsv"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_refresh(self, work: str = "work", **kwargs):
        polite = lambda delay: refresh_module.Polite(self.server.get, delay, tries=3, sleep=self.sleeps.append)  # noqa: E731
        return refresh_module.refresh(self.table, self.tmp / work, api=polite(1.0), files=polite(12.0),
                                      today="2027-01-05", **kwargs)

    def rows(self) -> dict[str, licences.StudyLicence]:
        return licences.read_study_table(self.table, licences.read_terms(self.folder / licences.TERMS_FILE))

    def test_a_vanished_and_an_added_study_are_reported_and_the_readme_keeps_its_review(self) -> None:
        self.server.studies["GCST5"] = {"terms_of_license": CC0, "full_summary_stats": directory("GCST5")}
        found, complete = self.run_refresh(add=["GCST5"])
        self.assertTrue(complete)
        self.assertEqual([(c.analysis_id, c.change, c.before, c.after) for c in found], [
            ("GCST4", "vanished", "CC0-1.0", "not-listed"), ("GCST5", "added", "", "CC0-1.0"),
        ])
        rows = self.rows()
        self.assertEqual((rows["GCST3"].licence, rows["GCST3"].note), ("CORECT-academic", "reviewed (fixture)"))
        self.assertEqual(rows["GCST4"].commercial_use, "unclear")
        self.assertIn("it was CC0-1.0 when read on 2026-12-27", rows["GCST4"].note)
        self.assertEqual({r.read_on for r in rows.values()}, {"2027-01-05"})
        report = (self.tmp / "work" / "changes.tsv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(report[0].split("\t"), list(refresh_module.CHANGES_COLUMNS))
        self.assertEqual(len(report), 3)

    def test_a_changed_readme_becomes_unreviewed_and_unclear(self) -> None:
        self.server.files[directory("GCST3").replace("http://", "https://") + "/README.txt"] = b"new terms\n"
        found, _ = self.run_refresh()
        self.assertIn(("GCST3", "licence", "CORECT-academic", "unreviewed"), [
            (c.analysis_id, c.change, c.before, c.after) for c in found])
        row = self.rows()["GCST3"]
        self.assertEqual((row.commercial_use, row.share_adaptations), ("unclear", "unclear"))
        self.assertIn("changed since it was reviewed", row.note)
        self.assertEqual((self.tmp / "work" / "readme" / "GCST3" / "README.txt").read_bytes(), b"new terms\n")

    def test_an_unread_study_leaves_the_table_alone_and_a_rerun_resumes(self) -> None:
        before = self.table.read_bytes()
        failing = "https://www.ebi.ac.uk/gwas/rest/api/v2/studies/GCST2"
        self.server.failing.add(failing)
        found, complete = self.run_refresh()
        self.assertFalse(complete)
        self.assertEqual([(c.analysis_id, c.change) for c in found if c.change == "unread"], [("GCST2", "unread")])
        self.assertEqual(self.table.read_bytes(), before)
        # Each refused request waited as Retry-After asked, and every request waited its delay.
        self.assertEqual(self.server.asked.count(failing), 3)
        self.assertIn(2.0, self.sleeps)
        self.server.failing.clear()
        self.server.asked.clear()
        found, complete = self.run_refresh()
        self.assertTrue(complete)
        # Only the study that was not read is asked again.
        self.assertEqual(self.server.asked, [failing])

    def test_a_failure_is_never_recorded_as_an_answer(self) -> None:
        """An error object with HTTP 200, another study's record, a 404 that is not the study
        service's, and a README directory that answers 404 are each unread, uncached and retried."""
        api = "https://www.ebi.ac.uk/gwas/rest/api/v2/studies/"
        error = json.dumps({"timestamp": "2026-12-28", "status": 500, "error": "Internal Server Error"}).encode()
        self.server.answers = {
            api + "GCST1": (200, error, {}),
            api + "GCST2": (200, json.dumps({"accession_id": "GCST9", "terms_of_license": CC0}).encode(), {}),
            api + "GCST4": (404, json.dumps({"status": 404, "error": "Not Found", "path": "/gwas/rest"}).encode(), {}),
            directory("GCST3").replace("http://", "https://") + "/": (404, b"", {}),
        }
        before = self.table.read_bytes()
        found, complete = self.run_refresh()
        self.assertFalse(complete)
        self.assertEqual(sorted((c.analysis_id, c.change) for c in found),
                         [("GCST1", "unread"), ("GCST2", "unread"), ("GCST3", "unread"), ("GCST4", "unread")])
        self.assertEqual(self.table.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in (self.tmp / "work").rglob("*") if p.is_file()),
                         ["GCST3.json", "changes.tsv"])
        self.server.answers.clear()
        found, complete = self.run_refresh()
        self.assertTrue(complete)
        self.assertEqual([(c.analysis_id, c.change) for c in found], [("GCST4", "vanished")])
        self.assertEqual(self.rows()["GCST1"].licence, "CC0-1.0")
        self.assertEqual(self.rows()["GCST3"].licence, "CORECT-academic")

    def test_add_reads_ids_one_per_line_or_from_an_analysis_id_column(self) -> None:
        for name, text in (("lines.txt", "GCST1\nGCST2\n"), ("one-column.tsv", "analysis_id\nGCST1\nGCST2\n"),
                           ("roster.tsv", "analysis_id\tnote\nGCST1\tx\nGCST2\ty\n")):
            with self.subTest(name=name):
                path = self.tmp / name
                path.write_text(text, encoding="utf-8")
                self.assertEqual(refresh_module.read_ids(path), ["GCST1", "GCST2"])

    def test_requests_are_one_at_a_time_and_spaced(self) -> None:
        self.run_refresh()
        api = [u for u in self.server.asked if "/rest/api/" in u]
        self.assertEqual(len(api), 4)
        self.assertEqual(self.sleeps.count(1.0), 3)
        self.assertEqual(self.sleeps.count(12.0), 1)

    def test_a_dry_run_reports_and_writes_nothing(self) -> None:
        before = self.table.read_bytes()
        found, complete = self.run_refresh(dry_run=True)
        self.assertTrue(complete)
        self.assertEqual(self.table.read_bytes(), before)
        self.assertEqual([c.change for c in found], ["vanished"])

    def test_the_committed_evidence_reproduces_the_committed_table(self) -> None:
        """A refresh over the answers of 28 December, of 30 December for the 356 studies OGS-00009
        was to take, of 1 January for OGS-00032's 569 and OGS-00036's 469, and of 2 January for
        OGS-00039's 731, OGS-00040's and OGS-00041's, changes nothing (the evidence is outside git).

        The 27 December answers were read before a record was checked to be its study's own,
        so they were read again: a refresh trusts no answer it cannot check.
        """
        header, *rows = (COMMITTED / "gwas-catalog-ssf.tsv").read_text(encoding="utf-8").splitlines(keepends=True)
        for day in ("2026-12-28", "2026-12-30", "2027-01-01", "2027-01-02"):
            evidence = Path(f"/data/opengwasdb/work/licences/evidence-{day}")
            if not evidence.is_dir():
                self.skipTest(f"{evidence} is on the build host only")
            with self.subTest(day):
                table = self.tmp / day / "gwas-catalog-ssf.tsv"
                shutil.copytree(COMMITTED, table.parent)
                read = "".join([header, *(row for row in rows if row.split("\t")[4] == day)])
                table.write_text(read, encoding="utf-8")
                work = self.tmp / f"evidence-{day}"
                shutil.copytree(evidence, work)
                (work / "changes.tsv").unlink(missing_ok=True)
                offline = refresh_module.Polite(lambda url: (_ for _ in ()).throw(AssertionError(url)), 0, tries=1)
                found, complete = refresh_module.refresh(table, work, api=offline, files=offline, today=day)
                self.assertTrue(complete)
                self.assertEqual(found, [])
                self.assertEqual(table.read_text(encoding="utf-8"), read)


class LeftOutTest(unittest.TestCase):
    """`python3 -m ogstores.licences` lists, by Store, what a commercial-safe copy would leave out."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="licences_left_out_"))
        self.registry = self.tmp / "stores"
        write_tables(self.tmp, [
            study_row("GCST1", "CC0-1.0", "yes", "yes"), study_row("GCST2", "CORECT-academic", "no", "yes"),
            study_row("GCST3", "EMBL-EBI-Terms-of-Use", "unclear", "unclear"),
        ])
        root = self.registry / "OGS-00001"
        root.mkdir(parents=True)
        (root / "release.yaml").write_text(yaml.safe_dump({"store_id": "OGS-00001", "status": "validated"}),
                                           encoding="utf-8")
        header = ["analysis_id", "source_analysis_id", "license", "exclude_from_build"]
        rows = [["GCST1", "GCST1", BLANKET, ""], ["GCST2", "GCST2", "CORECT-academic", ""],
                ["GCST3", "GCST3", BLANKET, ""], ["ukb-b-1", "", "UK Biobank terms of access", ""],
                ["GCST4", "GCST4", BLANKET, "true"]]
        (root / "analyses.tsv").write_text("".join("\t".join(r) + "\n" for r in [header, *rows]), encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, *args: str) -> list[list[str]]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(licences.main(["--registry", str(self.registry), *args]), 0)
        return [line.split("\t") for line in out.getvalue().splitlines()]

    def test_only_commercial_use_yes_stays_and_each_left_out_row_says_why(self) -> None:
        lines = self.run_cli("OGS-00001")
        self.assertEqual(lines[0], list(licences.LEFT_OUT_COLUMNS))
        self.assertEqual([(r[1], r[3], r[4], r[5]) for r in lines[1:]], [
            ("GCST2", "CORECT-academic", "analyses.tsv", "no"),
            ("GCST3", "EMBL-EBI-Terms-of-Use", "licence_table", "unclear"),
            ("ukb-b-1", "UK Biobank terms of access", "analyses.tsv", ""),
        ])
        self.assertEqual(lines[3][6], "no licence table describes its licence")

    def test_the_summary_counts_by_store(self) -> None:
        self.assertEqual(self.run_cli("--summary"), [
            list(licences.SUMMARY_COLUMNS), ["OGS-00001", "4", "1", "1", "1", "1"],
        ])

    def test_each_manifest_is_read_once(self) -> None:
        """The listing and `licences-refresh --from-store` take rows from the one strict parse that admits them."""
        manifest = (self.registry / "OGS-00001" / "analyses.tsv").resolve()
        opened: list[str] = []
        real = io.open

        def counted(file, *args, **kwargs):
            if isinstance(file, (str, os.PathLike)) and Path(file).resolve() == manifest:
                opened.append(str(file))
            return real(file, *args, **kwargs)

        with mock.patch("builtins.open", counted), mock.patch("io.open", counted):
            _, summary = licences.left_out(self.registry, ["OGS-00001"])
            self.assertEqual(summary[0]["admitted"], "4")
            self.assertEqual(len(opened), 1, opened)
            opened.clear()
            self.assertEqual(refresh_module.store_study_ids(self.registry, "OGS-00001"), ["GCST1", "GCST2", "GCST3"])
            self.assertEqual(len(opened), 1, opened)


if __name__ == "__main__":
    unittest.main()
