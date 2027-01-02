#!/usr/bin/env python3
"""One Store from several BESD file sets: what a release records, plans, stages and refuses (#742).

Run from the repository root:
    python3 tests/besd-file-sets/test_besd_file_sets.py
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

from manifest_generation import candidate_workflow
from manifest_generation.candidate_workflow import CandidateError, besd_source_snapshot
from manifest_generation.acquisition_manifest import load_acquisition_manifest, pass_lineage_path
from manifest_generation.freeze import freeze, write_frozen_inventory
from manifest_generation.providers.besd import file_sets
from manifest_generation.selection import parse_selection
from manifest_generation.source_inventory import InventoryError, sha256_file
from manifest_generation.source_metadata_table import load_source_metadata_table
from ogstores import besd_sources, bundle, paths, release, resources
from ogstores.plan import needs_besd_file_sets, plan

STORE_ID = "OGS-00096"
SUMS = {"besd": "a" * 64, "epi": "b" * 64, "esi": "c" * 64}
SETS = [
    {"besd_prefix": "/raw/Liver", "tissue": "Liver", "indel_references": "/raw/Liver.indels.tsv.gz",
     "sha256": {**SUMS, "indel_references": "d" * 64}},
    {"besd_prefix": "/raw/Testis", "tissue": "Testis", "sha256": SUMS},
]
TABLE = (
    "besd_prefix\ttissue\tindel_references\n"
    "/raw/Liver\tLiver\t/raw/Liver.indels.tsv.gz\n/raw/Testis\tTestis\t\n"
)
OPTIONS = {"source-build": "hg38", "id-separator": "__"}


class ReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.stores, self.artifacts = Path(scratch.name) / "stores", Path(scratch.name) / "artifacts"
        self.write()
        self.staged = paths.besd_file_sets_path(STORE_ID, root=self.artifacts)

    def write(self, snapshot: dict | None = None, options: dict | None = None) -> bundle.Bundle:
        directory = self.stores / STORE_ID
        directory.mkdir(parents=True, exist_ok=True)
        documents = {
            "release.yaml": {
                "store_id": STORE_ID, "label": "fixture", "association_coverage": "cis", "status": "accepted",
                "source_snapshot": {"besd_file_sets": SETS} if snapshot is None else snapshot,
            },
            "build.yaml": {
                "store_id": STORE_ID, "layout": "ragged", "completion_state": "observed_only",
                "build": {"command": "build-ragged-besd", "options": OPTIONS if options is None else options},
                "post": {"top_hits": False, "overview": False, "validate": True},
            },
        }
        for name, document in documents.items():
            (directory / name).write_text(yaml.safe_dump(document), encoding="utf-8")
        (directory / "analyses.tsv").write_text("analysis_id\nG1__Liver\n", encoding="utf-8")
        return self.load()

    def load(self) -> bundle.Bundle:
        return bundle.load(STORE_ID, registry_root=self.stores)

    def test_the_build_reads_the_staged_table_and_every_file_it_names(self) -> None:
        build = plan(self.load(), artifact_root=self.artifacts)[0]
        self.assertEqual(build.argv[:3], ["opengwasdb", "build-ragged-besd", str(self.staged)])
        self.assertEqual(build.argv.count("--file-sets"), 1)
        self.assertEqual(build.argv[build.argv.index("--id-separator") + 1], "__")
        self.assertEqual([str(p) for p in build.inputs if "/raw/" in str(p)], [
            "/raw/Liver.esi", "/raw/Liver.epi", "/raw/Liver.besd", "/raw/Liver.indels.tsv.gz",
            "/raw/Testis.esi", "/raw/Testis.epi", "/raw/Testis.besd",
        ])
        self.assertIn(self.staged, build.inputs)
        self.assertTrue(needs_besd_file_sets(self.load()))

    def test_one_file_set_plans_as_it_did(self) -> None:
        build = plan(self.write({"besd_prefix": "/raw/Liver"}, {"source-build": "hg38"}), artifact_root=self.artifacts)[0]
        self.assertEqual(build.argv[2], "/raw/Liver")
        self.assertNotIn("--file-sets", build.argv)
        self.assertNotIn(self.staged, build.inputs)
        self.assertFalse(needs_besd_file_sets(self.load()))

    def test_the_table_is_the_one_the_engine_reads_and_a_changed_list_rewrites_it(self) -> None:
        stale = lambda: release.stale_besd_file_sets_outputs([STORE_ID], self.stores, self.artifacts)  # noqa: E731
        self.assertEqual(stale(), [])
        resources.stage_besd_file_sets(self.load(), self.staged)
        self.assertEqual(self.staged.read_text(encoding="utf-8"), TABLE)
        self.assertEqual(stale(), [])
        self.write({"besd_file_sets": SETS[:1]})
        self.assertEqual(stale(), [str(self.staged)])
        with self.assertRaisesRegex(resources.ReferenceResourceError, "lists no besd_file_sets"):
            resources.stage_besd_file_sets(self.write({"besd_prefix": "/raw/Liver"}), self.staged)

    def test_what_a_release_may_not_say_is_refused_by_the_check_and_the_plan(self) -> None:
        many = {"besd_file_sets": SETS}
        cases = {
            "both besd_prefix and": ({**many, "besd_prefix": "/raw/Liver"}, OPTIONS),
            "at least one": ({"besd_file_sets": []}, OPTIONS),
            "must be a mapping of": ({"besd_file_sets": [{"besd_prefix": "/raw/Liver"}]}, OPTIONS),
            "optionally": ({"besd_file_sets": [{**SETS[0], "tisue": "x"}]}, OPTIONS),
            "not a plain": ({"besd_file_sets": [{**SETS[0], "tissue": "a\tb"}]}, OPTIONS),
            "not an absolute": ({"besd_file_sets": [{**SETS[1], "besd_prefix": "raw/Testis"}]}, OPTIONS),
            "names besd_prefix /raw/Testis again": ({"besd_file_sets": [SETS[1], {**SETS[1], "tissue": "Liver"}]}, OPTIONS),
            "names tissue Testis again": ({"besd_file_sets": [SETS[1], {**SETS[1], "besd_prefix": "/raw/Liver"}]}, OPTIONS),
            "sha256 must be a mapping of esi, epi, besd, indel_references": (
                {"besd_file_sets": [{**SETS[1], "indel_references": "/raw/x"}]}, OPTIONS),
            "sha256 must be a mapping of esi, epi, besd to": (
                {"besd_file_sets": [{**SETS[1], "sha256": {**SUMS, "epi": "abc"}}]}, OPTIONS),
            "'.', '_' and '-'": (many, {**OPTIONS, "id-separator=--": True}),
            "id-separator, which": (many, {**OPTIONS, "id-separator": "::"}),
            "id-separator, which joins": (many, {**OPTIONS, "id-separator": None}),
            "a string of letters": (many, {"source-build": "hg38", "id-separator=__": True}),
            "must declare id-separator": (many, {"source-build": "hg38"}),
            "does not take it": (many, {**OPTIONS, "indel-references": "/raw/x"}),
            "must not set ..chain-file": (many, {**OPTIONS, "chain-file": "/x"}),
            "must not set ..file-sets": (many, {**OPTIONS, "file-sets": True}),
        }
        for message, (snapshot, options) in cases.items():
            with self.subTest(message):
                written = self.write(snapshot, options)
                self.assertRegex("\n".join(bundle.check(written, registry_root=self.stores)), message)
                with self.assertRaisesRegex(ValueError, message):
                    plan(written, artifact_root=self.artifacts)

    def test_the_build_step_reads_the_list_as_it_is_now_and_the_indel_tables_it_names(self) -> None:
        prefix, indels = self.stores.parent / "Liver", self.stores.parent / "Liver.indels.tsv.gz"
        listed = {"besd_prefix": str(prefix), "tissue": "Liver", "indel_references": str(indels)}
        for path in besd_sources.input_files([listed]):
            path.write_bytes(path.suffix.encode())
        listed["sha256"] = {name: sha256_file(path) for name, path in besd_sources.checksum_names(listed).items()}
        loaded = self.write({"besd_file_sets": [listed]})
        self.staged.parent.mkdir(parents=True)
        self.staged.write_text("stale\n", encoding="utf-8")
        resources.check_besd_file_sets_for_step(loaded, self.artifacts, ["/another/input"])
        self.assertEqual(self.staged.read_text(encoding="utf-8"), "stale\n")
        resources.check_besd_file_sets_for_step(loaded, self.artifacts, [self.staged])
        self.assertEqual(self.staged.read_text(encoding="utf-8"), besd_sources.table_text([listed]))
        for path in (indels, Path(f"{prefix}.besd")):
            kept = path.read_bytes()
            path.write_bytes(b"another tissue's")
            with self.assertRaisesRegex(resources.ReferenceResourceError, rf"1 BESD source.*{path} \(Liver\)"):
                resources.check_besd_file_sets_for_step(loaded, self.artifacts, [self.staged])
            path.write_bytes(kept)

    def test_a_runtime_without_the_option_is_refused_only_for_a_release_that_needs_it(self) -> None:
        scheduled = [(str(self.artifacts), STORE_ID)]
        with mock.patch.object(resources, "_probe_flag", return_value=False) as probe:
            with self.assertRaisesRegex(resources.BesdFileSetsRuntimeError, "0.60.0"):
                resources.verify_besd_file_sets_for_releases(scheduled, registry_root=self.stores, executable="e")
            self.write({"besd_prefix": "/raw/Liver"}, {"source-build": "hg38"})
            probe.reset_mock()
            resources.verify_besd_file_sets_for_releases(scheduled, registry_root=self.stores, executable="e")
            probe.assert_not_called()


class CandidateTests(unittest.TestCase):
    def snapshot(self, table: str | None = TABLE, acquired=SETS, written_for="m", rows=(("G1", "Liver"), ("G1", "Testis")), **options) -> dict:
        with tempfile.TemporaryDirectory() as scratch:
            path = None
            if table is not None:
                path = Path(scratch) / "file-sets.tsv"
                path.write_text(table, encoding="utf-8")
            config = SimpleNamespace(
                build_command=besd_sources.BESD_COMMAND, build_options={**OPTIONS, **options},
                base=SimpleNamespace(build=SimpleNamespace(besd_file_sets=path), inventory_provenance_path=Path("p")))
            # As `providers.besd.file_sets` records them, with what the release does not take.
            run = {"sha256": written_for, "file_sets": [{**entry, "sample_size": 9, "analyses": 1} for entry in acquired]}
            frozen = {"acquisition_manifest": {"original": {"sha256": "m"}}}
            with (mock.patch.object(candidate_workflow, "frozen_pass_lineage", return_value=run),
                  mock.patch.object(candidate_workflow, "load_provenance", return_value=frozen)):
                return besd_source_snapshot(config, [
                    SimpleNamespace(source_file=f"/raw/{tissue}", source_probe_id=probe, analysis_id=f"{probe}__{tissue}")
                    for probe, tissue in rows
                ])

    def test_the_configs_table_becomes_the_releases_list(self) -> None:
        self.assertEqual(self.snapshot(), {"besd_file_sets": SETS, "source_genome_build": "hg38"})

    def test_a_table_that_is_not_the_selections_is_refused(self) -> None:
        for message, arguments in {
            "/raw/Testis has 1, 0 selected": {"rows": [("G1", "Liver")]},
            "/raw/Lung has 0, 1 selected": {"rows": [("G1", "Liver"), ("G1", "Testis"), ("G1", "Lung")]},
            "are not <probe>": {"id-separator": "--"},
            "names several": {"table": None},
            "one for each column": {"table": TABLE + "/raw/Lung\n"},
            "is not the table": {"table": TABLE.replace("Liver.indels", "Testis.indels")},
            "table of BESD file sets the Acquisition": {"acquired": []},
            "file sets the Acquisition Manifest was": {"written_for": "another manifest"},
        }.items():
            with self.subTest(message), self.assertRaisesRegex(CandidateError, message):
                self.snapshot(**arguments)


class ConnectorTests(unittest.TestCase):
    """Two tissues measuring the same two genes, the first's file set corrected by this package."""

    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        genes = "".join(f"1\tENSG0000000000{n}.1\t0\t{n}00\tGENE{n}\t+\n" for n in (1, 2))
        for tissue in ("Liver", "Testis"):
            for suffix, text in ((".besd", tissue), (".esi", "1\trs1\t0\t10\tA\tG\t0.1\n"), (".epi", genes)):
                (self.root / f"{tissue}{suffix}").write_text(text, encoding="utf-8")
        (self.root / "Liver.indels.tsv.gz").write_bytes(b"indels")
        self.published = self.root / "published" / "Liver"
        self.published.parent.mkdir()
        Path(f"{self.published}.epi").write_text(genes, encoding="utf-8")
        self.corrected = self.root / "Liver.published-values.yaml"
        self.corrected.write_text(yaml.safe_dump({
            "source": str(self.published), "source_besd_sha256": "a" * 64, "written_by": "corrector sha256:b",
            "besd_sha256": sha256_file(self.root / "Liver.besd"), "esi_sha256": sha256_file(self.root / "Liver.esi"),
            "indel_references_sha256": sha256_file(self.root / "Liver.indels.tsv.gz"),
        }), encoding="utf-8")
        self.sets = self.root / "sets.tsv"
        self.sets.write_text("besd_prefix\ttissue\tindel_references\n" + "".join(
            f"{self.root}/{tissue}\t{tissue}\t{indels}\n"
            for tissue, indels in (("Liver", self.root / "Liver.indels.tsv.gz"), ("Testis", ""))), encoding="utf-8")
        self.sizes = self.root / "sizes.tsv"
        self.sizes.write_text("tissue\tsample_size\nLiver\t208\nTestis\t322\n", encoding="utf-8")
        self.acquired, self.described = self.root / "acquired.tsv", self.root / "described.tsv"

    def corrected_unlink(self) -> None:
        self.corrected.unlink()

    def write(self) -> int:
        return file_sets.write(
            [{k: v for k, v in row.items() if v} for row in file_sets.read_table(self.sets, besd_sources.COLUMNS)],
            file_sets.read_sample_sizes(self.sizes), separator="__", first_author="GTEx", publication_pmid="1",
            source_url="https://example.org/", acquisition_manifest=self.acquired, source_metadata=self.described)

    def test_an_analysis_is_a_gene_in_a_tissue_with_that_tissues_facts(self) -> None:
        self.assertEqual(self.write(), 4)
        self.assertEqual(list(load_source_metadata_table(self.described).analysis_ids), [f"ENSG0000000000{n}.1__{tissue}" for tissue in ("Liver", "Testis") for n in (1, 2)])
        manifest = load_acquisition_manifest(self.acquired)
        liver, testis = (manifest.entry(f"ENSG00000000001.1__{tissue}") for tissue in ("Liver", "Testis"))
        self.assertEqual((liver.location, liver.sha256), (f"{self.root}/Liver", sha256_file(self.root / "Liver.besd")))
        self.assertEqual(liver.lineage.original_location, str(self.published))
        self.assertIsNone(testis.lineage)
        text = self.described.read_text(encoding="utf-8").splitlines()
        size = text[0].split("\t").index("sample_size")
        self.assertEqual([line.split("\t")[size] for line in text[1:]], ["208", "208", "322", "322"])
        passed = yaml.safe_load(pass_lineage_path(self.acquired).read_text(encoding="utf-8"))
        self.assertEqual([entry["analyses"] for entry in passed["file_sets"]], [2, 2])
        for entry in passed["file_sets"]:
            self.assertEqual(entry["sha256"], {name: sha256_file(path) for name, path in besd_sources.checksum_names(entry).items()})

    def test_a_frozen_inventory_names_a_file_sets_lineage_once(self) -> None:
        self.write()
        frozen = freeze(snapshot_id="s", source_collection_id="c", metadata_table=self.described,
                        acquisition_manifest=self.acquired, selection=parse_selection({"all": True}))
        provenance = self.root / "s.meta.yaml"
        write_frozen_inventory(frozen, self.root / "s.tsv", provenance)
        self.assertEqual(yaml.safe_load(provenance.read_text(encoding="utf-8"))["lineage"], [{
            "file_set": f"{self.root}/Liver", "analyses": 2, "original_location": str(self.published),
            "original_sha256": "a" * 64, "reformat_tool": "corrector sha256:b"}])

    def test_what_does_not_agree_is_refused_and_nothing_is_written(self) -> None:
        def sizes(text: str):
            return lambda: self.sizes.write_text("tissue\tsample_size\n" + text, encoding="utf-8")
        for message, change in {
            "different tissues": sizes("Liver\t208\n"),
            "names a tissue twice": sizes("Liver\t208\nLiver\t208\n"),
            "not a whole number": sizes("Liver\t208\nTestis\t0\n"),
            "another besd_sha256": lambda: (self.root / "Liver.besd").write_text("changed", encoding="utf-8"),
            "2 file set.s. are not named for their tissue": lambda: self.sets.write_text(
                self.sets.read_text(encoding="utf-8").replace("\tLiver\t", "\tx\t").replace("\tTestis\t", "\tLiver\t")
                .replace("\tx\t", "\tTestis\t"), encoding="utf-8"),
            "another tissue's original": lambda: self.corrected.write_text(self.corrected.read_text(encoding="utf-8").replace(
                str(self.published), str(self.published.with_name("Testis"))), encoding="utf-8"),
            "another epi_sha256": lambda: Path(f"{self.published}.epi").write_text("reordered", encoding="utf-8"),
            "another indel_references_sha256": lambda: (self.root / "Liver.indels.tsv.gz").write_bytes(b"Testis"),
            "to show that it is this file set's": self.corrected_unlink,
            "names no original": lambda: self.corrected.write_text("written_by: another tool\n", encoding="utf-8"),
        }.items():
            with self.subTest(message):
                self.setUp()
                change()
                with self.assertRaisesRegex(InventoryError, message):
                    self.write()
                self.assertFalse(self.acquired.exists() or self.described.exists())
        self.setUp()
        self.write()
        with self.assertRaisesRegex(InventoryError, "exists"):
            self.write()


if __name__ == "__main__":
    unittest.main()
