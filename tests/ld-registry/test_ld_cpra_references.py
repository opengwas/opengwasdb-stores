#!/usr/bin/env python3
"""The CPRA LD references and completion panels of the 0.4.0 rebuild, registered (stores#576, opengwasdb#526).

Four seams, and only these:

1. a record carries both of its Store's digests, each named: the registry's
   `provenance_sha256` and the engine's own (`engine_provenance_sha256`, ADR 0106
   §4), the one a panel's sources and a Clumps entry name; the two differ
   wherever the provenance holds a non-ASCII character;
2. a converted CPRA import (`opengwasdb ld convert-legacy`, #532) records its
   donor, its donor-rows-only ruling and its frequency basis, and leaves its
   per-chromosome conversion ledger in the Store;
3. a CPRA-native panel's declaration names its digest, its Byte Genome digest
   and its source Stores by OGL id and engine digest; the index refuses one
   whose source is not a record of that digest, or of another genome. A source
   that is a published LD release (`panukb_matrix`) has no record, so it names
   its URL in place of an id, and the release must be the panel's ancestry's;
4. the real records and declarations: OGL-00001 to OGL-00011, OGL-00013 and OGL-00014.

No test opens a Store or a panel directory: writes take a stub `ld info`, and
the real records' digests are literals read from the Stores on 7 December 2026
(`ops/576/identity-after.jsonl`, `ops/576/panel-digests.txt` in the #526 run).

Run from the repository root:
    python3 tests/ld-registry/test_ld_cpra_references.py
"""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from ld_registry import index as ld_index
from ld_registry import panels, record, writer

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
REFERENCE_RESOURCES = Path("resources", "reference-resources")
GENOME = "263979d2475a76b5396c58dbeee0138d3548cf5011f53f2189662466c789e258"
PERSON = {"label": "a-label", "status": "built", "licence": "to confirm", "access_posture": "public",
          "used_for": "a use",
          "rebuild": {"repository": "opengwas/opengwasdb", "version": "v0", "script": "s", "commands": ["c"]}}


def engine_digest(info: dict[str, Any]) -> str:
    """ADR 0106 §4's digest, as the engine's `opengwasdb.ld.format.provenance.provenance_sha256` computes it."""
    text = json.dumps(info, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def one_store_info() -> dict[str, Any]:
    """The one-Store EUR proof's `ld info` (format 0.3.0; tests/ld-registry/test_ld_stores_xymt.py's fixture)."""
    return json.loads((FIXTURES / "ld-info-one-store-eur-chr22-y-mt.json").read_text(encoding="utf-8"))


def converted_info() -> dict[str, Any]:
    """The sorted-form Pan-UKB EUR Store's trimmed `ld info`, made a 0.3.0 CPRA conversion in the shape #532's Store records."""
    info = json.loads((FIXTURES / "ld-info-panukb-eur.json").read_text(encoding="utf-8"))
    info["format_version"] = "0.3.0"
    info["cpra_normal_form"] = {"alleles": "ref_alt", "signed_for": "alt", "indels": "left_aligned",
                                "sequence": {"assembly": "GRCh38", "digest": GENOME}}
    description = json.loads(info["source"]["description"])
    description["transformation"] = "r signed for ALT: each shared code times s_i × s_j (s = −1 where A1 was REF)"
    description["converted_from"] = {
        "path": "/ld/panukb-EUR-X-k15/panukb-EUR-X-k15.store", "format_version": "0.2.0", "far_bp": 8032456,
        "provenance_sha256": "4" * 64, "bindings_sha256": {"1": "b" * 64, "X": "c" * 64},
    }
    description["donor_rows_only"] = {"cpra_sha256": "d" * 64, "rows_excluded": 519, "ruling": "2026-12-02"}
    description["frequency"] = {"basis": "dosage_mean_over_2n", "n": 420542, "commit": "2" * 40,
                                "url": "https://github.com/atgu/ukbb_pan_ancestry/blob/x/compute_ld_matrix.py"}
    description["conversion"] = {"1": {"parts": ["part-0-0"], "rows": {"shared": 10}}}
    info["source"]["description"] = json.dumps(description, ensure_ascii=False)
    return info


def runner_of(info: dict[str, Any]):
    def run(argv):
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(info), stderr="")
    return run


class TempCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.ld_root = self.tmp / "stores" / "ld"
        self.resources = self.tmp / REFERENCE_RESOURCES

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def genotype_store(self, info: dict[str, Any]) -> Path:
        store = self.tmp / "store"
        for fileset in info["filesets"]:
            for ext in ("pgen", "psam", "pvar"):
                path = (store / fileset[ext]["path"]).resolve()
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("wb") as handle:
                    handle.truncate(fileset[ext]["size"])
        store.mkdir(exist_ok=True)
        return store

    def write(self, info: dict[str, Any], ld_id: str = "OGL-00099") -> dict[str, Any]:
        location = self.genotype_store(info) if "filesets" in info else self.tmp / "x.store"
        done = writer.write_record(self.ld_root, ld_id, location, runner=runner_of(info), size=lambda _: 1,
                                   measure_links=lambda _: {})
        return yaml.safe_load(done.path.read_text(encoding="utf-8"))

    def write_person(self, ld_id: str, **fields: Any) -> dict[str, Any]:
        """A record with its person fields, as the registry holds it once a person has written them."""
        path = record.record_path(self.ld_root, ld_id)
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        document.update({**copy.deepcopy(PERSON), **fields})
        path.write_text(yaml.safe_dump(document, sort_keys=False, allow_unicode=True), encoding="utf-8")
        return document


class TestBothStoreDigests(TempCase):
    """Seam 1."""

    def test_the_writer_records_the_engines_digest_beside_the_registrys(self) -> None:
        info = one_store_info()
        document = self.write(info)
        self.assertEqual(document["engine_provenance_sha256"], engine_digest(info))
        self.assertEqual(document["provenance_sha256"],
                         hashlib.sha256(json.dumps(info, sort_keys=True, separators=(",", ":")).encode()).hexdigest())

    def test_the_two_digests_differ_where_the_provenance_holds_a_non_ascii_character(self) -> None:
        info = one_store_info()
        info["source"]["description"] = "HGDP+1kGP, converted by build-inputs §3"
        document = self.write(info)
        self.assertNotEqual(document["engine_provenance_sha256"], document["provenance_sha256"])

    def test_a_0_3_0_record_without_the_engines_digest_is_invalid(self) -> None:
        document = self.write(one_store_info())
        document.pop("engine_provenance_sha256")
        errors = record.validate(document, Path("OGL-00099/record.yaml"))
        self.assertIn("engine_provenance_sha256", {e.field for e in errors})

    def test_a_malformed_engine_digest_is_refused(self) -> None:
        document = self.write(one_store_info())
        for bad in ("A" * 64, "a" * 63, 7):
            with self.subTest(bad=bad):
                document["engine_provenance_sha256"] = bad
                errors = record.validate(document, Path("OGL-00099/record.yaml"))
                self.assertIn("engine_provenance_sha256", {e.field for e in errors})

    def test_a_rewrite_of_another_store_is_refused_naming_the_engine_digest(self) -> None:
        self.write(one_store_info())
        other = one_store_info()
        other["build"]["created_at"] = "2026-12-04T00:00:00Z"
        with self.assertRaises(writer.WriterRefusal) as caught:
            self.write(other)
        self.assertIn("engine_provenance_sha256", str(caught.exception))


class TestAConvertedImport(TempCase):
    """Seam 2."""

    def test_its_record_keeps_the_donor_the_ruling_and_the_frequency_basis(self) -> None:
        info = converted_info()
        description = json.loads(info["source"]["description"])
        written = self.write(info)["provenance"]["source_description"]
        for key in ("converted_from", "donor_rows_only", "frequency"):
            self.assertEqual(written[key], description[key], key)

    def test_its_conversion_ledger_stays_in_the_store(self) -> None:
        self.assertNotIn("conversion", self.write(converted_info())["provenance"]["source_description"])

    def test_its_record_validates_once_a_person_has_written_their_fields(self) -> None:
        self.write(converted_info())
        document = self.write_person("OGL-00099", licence="CC BY 4.0")
        self.assertEqual(record.validate(document, record.record_path(self.ld_root, "OGL-00099")), [])

    def test_a_malformed_donor_is_refused_naming_the_field(self) -> None:
        self.write(converted_info())
        document = self.write_person("OGL-00099", licence="CC BY 4.0")
        for field, bad in (("provenance_sha256", "X"), ("path", "relative/donor.store"), ("format_version", None)):
            with self.subTest(field=field):
                changed = copy.deepcopy(document)
                changed["provenance"]["source_description"]["converted_from"][field] = bad
                errors = record.validate(changed, Path("OGL-00099/record.yaml"))
                self.assertIn(f"provenance.source_description.converted_from.{field}", {e.field for e in errors})

    def test_an_unknown_frequency_field_is_still_refused(self) -> None:
        self.write(converted_info())
        document = self.write_person("OGL-00099", licence="CC BY 4.0")
        document["provenance"]["source_description"]["frequency"]["bases"] = "x"
        errors = record.validate(document, Path("OGL-00099/record.yaml"))
        self.assertIn("provenance.source_description.frequency.bases", {e.field for e in errors})


#: Pan-UKB's published EUR matrix, as a panel read from it directly names it (opengwasdb ADR 0121).
RELEASE = {"kind": "panukb_matrix", "id": "UKBB.EUR.ldadj", "digest": "7" * 64, "url": "https://example.org/UKBB.EUR.ldadj."}


def cpra_panel_declaration(sources: list[dict[str, Any]], sequence: str = GENOME) -> dict[str, Any]:
    return {
        "resource_id": "cpra-eur-ld-0123abcd",
        "label": "A CPRA-native panel",
        "kind": "ld_panel",
        "ancestry": ["EUR"],
        "genome_build": "GRCh38",
        "location": "/ref/cpra-eur-ld-0123abcd/panel",
        "ancestry_dir": "EUR",
        "ld": {"representation": "eigendecomposition", "components_cumvar_target": 0.99, "n_blocks": 3},
        "cpra_panel": {"digest": "0123abcd" + "e" * 56, "sequence_digest": sequence, "sources": sources},
        "ld_ids": {"EUR": "OGL-00050"},
        "source": {"cohort": "a cohort"},
        "status": "available",
        "used_for": "reference completion",
        "licence": "to confirm",

        "access_posture": "public",
    }


def write_resource(resources: Path, document: dict[str, Any]) -> None:
    path = resources / document["resource_id"] / "resource.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


class TestACpraPanelsLineage(TempCase):
    """Seam 3."""

    def setUp(self) -> None:
        super().setUp()
        self.info = one_store_info()
        self.document = self.write(self.info, "OGL-00049")
        self.write_person("OGL-00049")
        self.source = {"ld_id": "OGL-00049", "kind": "genotype_store", "id": self.info["panel"]["id"],
                       "digest": engine_digest(self.info)}

    def rows(self, declaration: dict[str, Any]):
        write_resource(self.resources, declaration)
        return ld_index.resource_rows(self.ld_root, self.resources)

    def test_a_panel_whose_sources_are_records_of_its_genome_is_listed(self) -> None:
        listed = {row["ld_id"]: row for row in self.rows(cpra_panel_declaration([self.source]))}
        self.assertEqual(sorted(listed), ["OGL-00049", "OGL-00050"])
        self.assertEqual(listed["OGL-00050"]["location"], "/ref/cpra-eur-ld-0123abcd/panel/EUR")

    def test_a_source_that_is_no_record_is_refused_naming_it(self) -> None:
        with self.assertRaises(panels.PanelError) as caught:
            self.rows(cpra_panel_declaration([{**self.source, "ld_id": "OGL-00048"}]))
        self.assertIn("OGL-00048", str(caught.exception))
        self.assertIn("cpra-eur-ld-0123abcd", str(caught.exception))

    def test_a_source_of_another_digest_is_refused_naming_both(self) -> None:
        with self.assertRaises(panels.PanelError) as caught:
            self.rows(cpra_panel_declaration([{**self.source, "digest": "f" * 64}]))
        self.assertIn("f" * 64, str(caught.exception))
        self.assertIn(engine_digest(self.info), str(caught.exception))

    def test_a_source_named_by_the_registrys_digest_is_refused(self) -> None:
        self.info["source"]["description"] = "converted by §3"
        record.record_path(self.ld_root, "OGL-00049").unlink()
        self.write(self.info, "OGL-00049")
        document = self.write_person("OGL-00049")
        with self.assertRaises(panels.PanelError):
            self.rows(cpra_panel_declaration([{**self.source, "digest": document["provenance_sha256"]}]))

    def test_a_panel_of_another_genome_than_its_source_is_refused_naming_both(self) -> None:
        with self.assertRaises(panels.PanelError) as caught:
            self.rows(cpra_panel_declaration([{**self.source, "digest": engine_digest(self.info)}], sequence="9" * 64))
        self.assertIn("9" * 64, str(caught.exception))
        self.assertIn(GENOME, str(caught.exception))

    def test_a_source_of_another_kind_is_refused(self) -> None:
        with self.assertRaises(panels.PanelError) as caught:
            self.rows(cpra_panel_declaration([{**self.source, "kind": "ld_store"}]))
        self.assertIn("genotype_store", str(caught.exception))

    def test_a_published_release_is_a_source_beside_a_record(self) -> None:
        listed = {row["ld_id"] for row in self.rows(cpra_panel_declaration([RELEASE, self.source]))}
        self.assertEqual(listed, {"OGL-00049", "OGL-00050"})

    def test_a_record_beside_a_release_is_still_checked(self) -> None:
        with self.assertRaises(panels.PanelError) as caught:
            self.rows(cpra_panel_declaration([RELEASE, {**self.source, "digest": "f" * 64}]))
        self.assertIn("sources[1]", str(caught.exception))

    def test_a_malformed_release_source_is_refused_naming_it(self) -> None:
        cases = {
            "another ancestry's release": ({**RELEASE, "id": "UKBB.AFR.ldadj"}, "UKBB.EUR.ldadj"),
            "the group that is SAS's, for EUR": ({**RELEASE, "id": "UKBB.CSA.ldadj"}, "UKBB.EUR.ldadj"),
            "an id beside its URL": ({**RELEASE, "ld_id": "OGL-00049"}, "kind, id, digest, url"),
            "no URL": ({k: v for k, v in RELEASE.items() if k != "url"}, "kind, id, digest, url"),
            "a local path": ({**RELEASE, "url": "/data/x"}, "sources[0].url"),
            "a short digest": ({**RELEASE, "digest": "abc"}, "sources[0].digest"),
            "a kind that is neither": ({**RELEASE, "kind": "other_matrix"}, "sources[0]"),
            "a kind that is no name": ({**RELEASE, "kind": ["panukb_matrix"]}, "sources[0]"),
        }
        for name, (source, said) in cases.items():
            with self.subTest(name), self.assertRaises(panels.PanelError) as caught:
                self.rows(cpra_panel_declaration([source, self.source]))
            self.assertIn(said, str(caught.exception))

    def test_a_malformed_cpra_panel_section_is_refused_naming_the_field(self) -> None:
        for field, bad in (("digest", "short"), ("sequence_digest", None), ("sources", [])):
            with self.subTest(field=field):
                declaration = cpra_panel_declaration([self.source])
                declaration["cpra_panel"][field] = bad
                with self.assertRaises(panels.PanelError) as caught:
                    self.rows(declaration)
                self.assertIn(f"cpra_panel.{field}", str(caught.exception))

    def test_a_multi_ancestry_cpra_panel_is_refused(self) -> None:
        declaration = cpra_panel_declaration([self.source])
        declaration["ancestry"] = ["EUR", "AFR"]
        declaration["ld_ids"] = {"EUR": "OGL-00050", "AFR": "OGL-00051"}
        declaration.pop("ancestry_dir")
        declaration["ld"].pop("n_blocks")
        with self.assertRaises(panels.PanelError) as caught:
            self.rows(declaration)
        self.assertIn("one ancestry", str(caught.exception))


# What each artifact recorded when read on 7 December 2026, after its move.
STORES = {
    "OGL-00001": ("genotype_store", "hgdp1kgp-v2-EUR", "EUR",
                  "21021c04d52b38d1876e3e8fc246667841686f58a81ff82dd2b70e3ed03e5715",
                  "/data/opengwasdb/ld-stores/OGL-00001/hgdp1kgp-v2-EUR-k10.store"),
    "OGL-00002": ("genotype_store", "hgdp1kgp-v2-AFR", "AFR",
                  "c09582c312b78a3b4f34f0729310a89ecbbc6ee817ec49dd20a1a8218aadb8a8",
                  "/data/opengwasdb/ld-stores/OGL-00002/hgdp1kgp-v2-AFR-k10.store"),
    "OGL-00003": ("genotype_store", "hgdp1kgp-v2-AMR", "AMR",
                  "423676f0ada572d4a69fc7fbd8f22eb78c12ff3cff5b21a2719bd6f2640636a2",
                  "/data/opengwasdb/ld-stores/OGL-00003/hgdp1kgp-v2-AMR-k10.store"),
    "OGL-00004": ("genotype_store", "hgdp1kgp-v2-EAS", "EAS",
                  "fd1d793fa36150201cdccb9cff6ab216b47c6676f7d8441938e03d0a04fff6d1",
                  "/data/opengwasdb/ld-stores/OGL-00004/hgdp1kgp-v2-EAS-k10.store"),
    "OGL-00005": ("genotype_store", "hgdp1kgp-v2-SAS", "SAS",
                  "ab55bf54053ee88c25d2a6e9910ec2745b6853ee458e849a36950abb18f2aec9",
                  "/data/opengwasdb/ld-stores/OGL-00005/hgdp1kgp-v2-SAS-k10.store"),
    "OGL-00006": ("ld_store", "Pan-UKB-EUR", "EUR",
                  "9a85199ab110d88a29ccc7351048046f485e331e85cd360aa0900d86fad69cbd",
                  "/data/opengwasdb/ld-stores/OGL-00006/panukb-EUR-X-k15-cpra.store"),
}
PANELS = {
    "OGL-00007": ("panukb-hgdp1kgp-cpra-eur-ld-f22266a1", "EUR",
                  "f22266a1f0fdea17244c8c7daf3dda17dc668626e8d928f09ad90d91b419a300", ["OGL-00006", "OGL-00001"]),
    "OGL-00008": ("hgdp1kgp-v2-cpra-afr-ld-00c20e1c", "AFR",
                  "00c20e1c54afc59c8a715e91c59a4f97b425bb3dc14c333a5b428cf607956ac2", ["OGL-00002"]),
    "OGL-00011": ("hgdp1kgp-v2-cpra-amr-ld-d31c36b5", "AMR",
                  "d31c36b5904f6e6fc65f172092e9577d9e807794623fd125e26dda76fd0581ed", ["OGL-00003"]),
    "OGL-00009": ("hgdp1kgp-v2-cpra-eas-ld-9b18a84e", "EAS",
                  "9b18a84eb72ef79299c4cf21c613c1dbf3b6286a0f95d855299bfca27cee824f", ["OGL-00004"]),
    "OGL-00010": ("hgdp1kgp-v2-cpra-sas-ld-4a26006f", "SAS",
                  "4a26006feb1f3ef92e1ddc2e03f5150feb84f44fe4d566f5e68f34bef09de579", ["OGL-00005"]),
    "OGL-00013": ("panukb-hgdp1kgp-afr-ld", "AFR",
                  "2e41215d8be5e50fb8837bdcdffbfeba7aba23236727fe55b7ce64f005d48519", ["UKBB.AFR.ldadj", "OGL-00002"]),
    "OGL-00014": ("panukb-hgdp1kgp-eas-ld", "EAS",
                  "e9b43e1fa11f3ca1dd967e7e5059b299ea34c3206e97923b907f570bcbe18a9b", ["UKBB.EAS.ldadj", "OGL-00004"]),
    "OGL-00015": ("panukb-hgdp1kgp-amr-ld", "AMR",
                  "0305819c1c6727661edfb39ed62ca2b39d365c149a948c8d03a6831266631c2c", ["UKBB.AMR.ldadj", "OGL-00003"]),
    # Pan-UKB files its South Asian group under CSA (opengwasdb ADR 0121).
    "OGL-00016": ("panukb-hgdp1kgp-sas-ld", "SAS",
                  "828b0093278dd70eeb6ae6341a5400051417b23d86792a27ebcfb64e961db71d", ["UKBB.CSA.ldadj", "OGL-00005"]),
}
#: The panels kept in a directory named by their id (ADR 0042, amended 25 December 2026); the earlier ones keep their names.
KEPT_BY_ID = ("OGL-00013", "OGL-00014", "OGL-00015", "OGL-00016")


class TestTheRealReferences(unittest.TestCase):
    """Seam 4: the committed records and declarations of the 0.4.0 rebuild's references."""

    def setUp(self) -> None:
        self.records = {r["ld_id"]: r for r in record.valid_records(REPO_ROOT / "stores" / "ld")}
        self.panels = {}
        for path in sorted((REPO_ROOT / REFERENCE_RESOURCES).glob("*/resource.yaml")):
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
            for ancestry, ld_id in (document.get("ld_ids") or {}).items():
                self.panels[ld_id] = document

    def test_each_store_is_recorded_with_its_kind_location_and_both_digests(self) -> None:
        for ld_id, (kind, panel, ancestry, digest, location) in STORES.items():
            with self.subTest(ld_id=ld_id):
                found = self.records[ld_id]
                self.assertEqual((found["kind"], found["provenance"]["source_panel"], found["provenance"]["ancestry"],
                                  found["engine_provenance_sha256"], found["location"]),
                                 (kind, panel, ancestry, digest, location))
                # A Genotype Store's description holds "§" as text, so the two digests differ there; the CPRA
                # import's non-ASCII characters are inside its JSON-text description, escaped, so its two agree.
                differ = found["provenance_sha256"] != found["engine_provenance_sha256"]
                self.assertEqual(differ, kind == "genotype_store")
                self.assertEqual(found["provenance"]["format_version"], "0.3.0")
                self.assertEqual(found["provenance"]["cpra_normal_form"]["sequence"]["digest"], GENOME)

    def test_every_recorded_store_is_kept_under_its_id_and_label(self) -> None:
        self.assertEqual(set(self.records), set(STORES))
        for ld_id, found in self.records.items():
            with self.subTest(ld_id=ld_id):
                home = f"/data/opengwasdb/ld-stores/{ld_id}/{found['label']}.store"
                self.assertEqual(found["location"], home)
                for command in found["rebuild"]["commands"]:
                    self.assertIn(home, command)

    def test_no_store_record_names_a_scratch_path(self) -> None:
        for ld_id in STORES:
            with self.subTest(ld_id=ld_id):
                text = yaml.safe_dump(self.records[ld_id]["rebuild"])
                self.assertNotIn("/scratch/538-eur-one-store/", text)
                self.assertNotIn("/ops/575-ancestries/", text)
                self.assertNotIn("/scratch/532-convert/panukb-EUR-X-k15-cpra.store", text)

    def test_the_cpra_ld_store_records_its_donor(self) -> None:
        donor = self.records["OGL-00006"]["provenance"]["source_description"]["converted_from"]
        self.assertEqual((donor["path"], donor["format_version"], donor["provenance_sha256"]),
                         ("/data/opengwasdb/ld-stores/panukb-EUR-X-k15/panukb-EUR-X-k15.store", "0.2.0",
                          "4993e6b57b4644ff8b1815f31b675293e7d9501371ead522b47b99ad7050b94a"))
        self.assertEqual(self.records["OGL-00006"]["licence"], "CC BY 4.0")

    def test_each_panel_names_its_digest_genome_and_sources_by_id_and_engine_digest(self) -> None:
        for ld_id, (resource_id, ancestry, digest, sources) in PANELS.items():
            with self.subTest(ld_id=ld_id):
                document = self.panels[ld_id]
                self.assertEqual((document["resource_id"], document["ancestry"], document["kind"]),
                                 (resource_id, [ancestry], "ld_panel"))
                section = document["cpra_panel"]
                self.assertEqual((section["digest"], section["sequence_digest"]), (digest, GENOME))
                self.assertEqual([s.get("ld_id", s["id"]) for s in section["sources"]], sources)
                for source in section["sources"]:
                    if "ld_id" in source:
                        self.assertEqual(source["digest"], self.records[source["ld_id"]]["engine_provenance_sha256"])
                home = ld_id if ld_id in KEPT_BY_ID else resource_id
                self.assertEqual(document["location"], f"/data/opengwasdb/reference/{home}/panel")
                self.assertEqual(document["ancestry_dir"], ancestry)

    def test_the_index_accepts_the_real_lineage(self) -> None:
        listed = {row["ld_id"] for row in ld_index.resource_rows(REPO_ROOT / "stores" / "ld", REPO_ROOT / REFERENCE_RESOURCES)}
        self.assertTrue(set(STORES) | set(PANELS) <= listed)


if __name__ == "__main__":
    unittest.main()
