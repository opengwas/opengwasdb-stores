#!/usr/bin/env python3
"""`pixi run map-traits`: a new release's labels are assessed by default.

The contract: a phenotype label with no source term is sent once, ends in the
mapping table or in ``assessed.tsv``, and is then no longer unassessed, which is
what ``generate-candidate`` checks before it renders a bundle. A source's own
term, a molecular Analysis and a label already assessed are never sent.

Hermetic: a five-term ontology, the offline hashing embedder, a chooser that
answers from a dictionary, and a copied Reference Resource.
"""

from __future__ import annotations

import csv
import hashlib
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

from curation import map_traits, promotion
from curation import round as round_mod
from curation.chooser import NONE_SUITABLE, ChoiceResult
from curation.embedding import HashingEmbedder, build_ontology_embedding_store
from curation.ontology import build_index_from_obo, write_index
from manifest_generation.trait_ontology_mapping import load_canonical_trait_mapping_table

RELEASE = "efo/v3.94.0"
OBO = "format-version: 1.2\nontology: efo\n" + "".join(
    f'\n[Term]\nid: {curie}\nname: {name}\ndef: "{name}." [x:1]\n'
    for curie, name in (
        ("EFO:0004340", "body mass index"), ("MONDO:0004979", "asthma"), ("MONDO:0005148", "type 2 diabetes"),
        ("EFO:0004338", "body weight"), ("EFO:0004339", "body height"),
    )
)
COLUMNS = ("source_analysis_id", "source_trait_label", "source_trait_ontology_id", "source_trait_ontology_label",
           "target_symbol", "tissue")
ROWS = (
    ("A1", "Asthma", "", "", "", ""),
    ("A2", "asthma", "", "", "", ""),  # the same label, by the lookup's own key
    ("A3", '"Type 2" diabetes, self-reported', "", "", "", ""),
    ("A4", "body shape", "", "", "", ""),
    ("A5", "zzz", "", "", "", ""),
    ("A6", "Body mass index", "EFO:0004340", "body mass index", "", ""),
    ("A7", "DPM1", "", "", "DPM1", ""),
    ("A8", "ASTHMA", "", "", "", "lung"),  # a tissue alone is not a molecule
    ("A9", "", "", "", "", ""),
)
#: The label as the round asks it, lower-cased -> (term, confidence); the rest of the probability goes to none_suitable, or from it.
ANSWERS = {
    "asthma": ("MONDO:0004979", 0.97), '"type 2" diabetes, self-reported': ("MONDO:0005148", 0.6),
    "body shape": (NONE_SUITABLE, 0.95),
}


class DictionaryChooser:
    chooser_id, chooser_version = "jev", "jev-test"

    def __init__(self, fail: str = "") -> None:
        self.asked: list[str] = []
        self.fail = fail

    def choose(self, trait_label, candidates, *, trait_context=""):
        self.asked.append(trait_label)
        if trait_label == self.fail:
            raise round_mod.RoundStateError("no answer")
        term, confidence = ANSWERS[trait_label]
        rest = candidates[0].ontology_id if term == NONE_SUITABLE else NONE_SUITABLE
        probabilities = {candidate.ontology_id: 0.0 for candidate in candidates} | {NONE_SUITABLE: 0.0}
        probabilities |= {term: confidence, rest: round(1 - confidence, 6)}
        return ChoiceResult(term, probabilities, "jev", "jev-test", cost_usd=0.001)


class MapTraitsTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        (self.base / "efo.obo").write_text(OBO, encoding="utf-8")
        index = build_index_from_obo(self.base / "efo.obo", RELEASE)
        write_index(index, self.base / "index.json")
        self.embedder = HashingEmbedder()
        store = build_ontology_embedding_store(index, self.embedder, self.base / "chunks")
        store.save(self.base / "embeddings")

        self.resource = self.base / "resources/reference-resources/traits"
        self.resource.mkdir(parents=True)
        (self.resource / "mapping.tsv").write_text("\t".join(promotion.MAPPING_COLUMNS) + "\n", encoding="utf-8")
        self.declare(build_id=store.build_id)

        table = self.base / "snap.source-metadata.tsv"
        table.write_text("".join("\t".join(row) + "\n" for row in (COLUMNS, *ROWS)), encoding="utf-8")
        self.provenance = self.base / "snap.meta.yaml"
        self.provenance.write_text(yaml.safe_dump({"source_metadata_table": {"frozen": {
            "path": table.name, "sha256": hashlib.sha256(table.read_bytes()).hexdigest()}}}), encoding="utf-8")

    def declare(self, build_id: str) -> None:
        (self.resource / "resource.yaml").write_text(yaml.safe_dump({
            "resource_id": "traits", "kind": "trait_ontology_mapping", "version": 1,
            "location": "resources/reference-resources/traits/mapping.tsv",
            "assessment": {
                "index": str(self.base / "index.json"), "embeddings": str(self.base / "embeddings"),
                "embeddings_build_id": build_id, "model": str(self.base / "no-model"), "model_sha256": "0" * 64,
                "chooser": "jev", "chooser_model": "jev-test"},
        }, sort_keys=False), encoding="utf-8")

    def run_it(self, chooser: DictionaryChooser) -> map_traits.Outcome:
        return map_traits.map_traits(
            self.provenance, resource_dir=self.resource, rounds_root=self.base / "rounds",
            chooser=chooser, embedder=self.embedder, as_of="2027-01-01")

    def assessed(self) -> dict[str, dict[str, str]]:
        with (self.resource / "assessed.tsv").open(encoding="utf-8", newline="") as handle:
            return {row["trait_label"]: row
                    for row in csv.DictReader(handle, delimiter="\t", quoting=csv.QUOTE_NONE)}

    def test_only_phenotypes_without_a_source_term_are_assessed(self) -> None:
        self.assertEqual(
            map_traits.labels_to_assess(self.provenance, self.resource),
            {"Asthma": ["A1", "A2", "A8"], '"Type 2" diabetes, self-reported': ["A3"], "body shape": ["A4"], "zzz": ["A5"]})

    def test_every_label_ends_mapped_or_assessed_and_is_not_sent_again(self) -> None:
        chooser = DictionaryChooser()
        found = self.run_it(chooser)
        self.assertEqual(sorted(chooser.asked), sorted(ANSWERS))
        self.assertEqual((found.assessed, found.mapped, found.review, found.no_candidate), (4, 1, 1, 1))
        table = load_canonical_trait_mapping_table(self.resource)
        self.assertEqual(table.version, 2)
        self.assertEqual(dict(table.entries), {"asthma": ("MONDO:0004979", "asthma")})
        rows = self.assessed()
        self.assertEqual(set(rows), {'"type 2" diabetes, self-reported', "body shape", "zzz"})
        review = rows['"type 2" diabetes, self-reported']
        self.assertEqual((review["outcome"], review["best_ontology_id"]), ("review", "MONDO:0005148"))
        self.assertEqual(rows["body shape"]["outcome"], "no_suitable_term")
        self.assertEqual(rows["zzz"]["outcome"], "no_candidate")

        self.assertEqual(map_traits.labels_to_assess(self.provenance, self.resource), {})
        again = DictionaryChooser()
        self.assertEqual(self.run_it(again).assessed, 0)
        self.assertEqual(again.asked, [])

    def test_the_review_queue_can_be_decided(self) -> None:
        self.run_it(DictionaryChooser())
        (queue,) = self.resource.glob("review-queue-*.tsv")
        lines = queue.read_text(encoding="utf-8").splitlines()
        header, row = (line.split("\t") for line in lines)
        cells = dict(zip(header, row)) | {"review_decision": "accept", "curator": "C", "curated_at": "2027-01-02"}
        queue.write_text("\n".join("\t".join(r) for r in (header, [cells[c] for c in header])) + "\n")
        empty = self.base / "proposals.tsv"
        from curation.choice import PROPOSAL_COLUMNS
        empty.write_text("\t".join(PROPOSAL_COLUMNS) + "\n")
        promotion.run_promotion(proposals_path=empty, review_queue_path=self.base / "scratch.tsv",
                                reviewed_queue_path=queue, resource_dir=self.resource)
        self.assertIn('"type 2" diabetes, self-reported',
                      load_canonical_trait_mapping_table(self.resource).entries)

    def test_an_unanswered_label_writes_nothing_and_a_rerun_asks_only_for_it(self) -> None:
        before = {path.name: path.read_bytes() for path in self.resource.iterdir()}
        with self.assertRaisesRegex(map_traits.MapTraitsError, "1 failed.*nothing was written"):
            self.run_it(DictionaryChooser(fail="body shape"))
        self.assertEqual({path.name: path.read_bytes() for path in self.resource.iterdir()}, before)
        again = DictionaryChooser()
        self.run_it(again)
        self.assertEqual(again.asked, ["body shape"])

    def test_a_run_stopped_after_promotion_finishes_without_asking_again(self) -> None:
        with mock.patch.object(map_traits, "_append_assessed", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.run_it(DictionaryChooser())
        (shortlists,) = (self.base / "rounds").glob("*/shortlists.tsv")
        before = shortlists.read_bytes()
        self.assertIn("asthma", load_canonical_trait_mapping_table(self.resource).entries)
        again = DictionaryChooser()
        self.assertEqual(self.run_it(again).assessed, 3)
        self.assertEqual(shortlists.read_bytes(), before)
        self.assertEqual(again.asked, [])
        self.assertEqual({label: row["outcome"] for label, row in self.assessed().items()}, {
            '"type 2" diabetes, self-reported': "review", "body shape": "no_suitable_term", "zzz": "no_candidate"})
        self.assertEqual(list((self.base / "rounds").glob("*.pending")), [])

    def test_two_tables_never_share_a_round(self) -> None:
        pins = {"chooser": "jev"}
        self.assertNotEqual(*(map_traits._round_name("snap", ["a"], pins, self.base / d) for d in ("one", "two")))

    def test_a_source_term_in_an_unknown_form_does_not_stop_the_others(self) -> None:
        table = self.base / "snap.source-metadata.tsv"
        with table.open("a", encoding="utf-8") as handle:
            handle.write("\t".join(("B1", "gout", "bad-id", "gout", "", "")) + "\n")
        document = yaml.safe_load(self.provenance.read_text())
        document["source_metadata_table"]["frozen"]["sha256"] = hashlib.sha256(table.read_bytes()).hexdigest()
        self.provenance.write_text(yaml.safe_dump(document))
        found = map_traits.labels_to_assess(self.provenance, self.resource)
        self.assertIn("Asthma", found)
        self.assertNotIn("gout", found)

    def test_a_model_that_is_not_the_pinned_one_is_refused(self) -> None:
        with self.assertRaisesRegex(map_traits.MapTraitsError, "not the pinned model"):
            map_traits.map_traits(self.provenance, resource_dir=self.resource, rounds_root=self.base / "rounds",
                                  chooser=DictionaryChooser())

    def test_the_release_configs_own_table_is_the_one_assessed(self) -> None:
        config = self.base / "release.yaml"
        config.write_text(yaml.safe_dump({
            "source_collection": {"inventory": {"directory": "inv", "snapshot_id": "snap"}},
            "trait_ontology_mapping": {"reference_resource_id": "traits"},
            "reference_resources": [{"resource_id": "other", "location": "x"},
                                    {"resource_id": "traits", "location": "resources/reference-resources/traits"}],
        }), encoding="utf-8")
        provenance, table = map_traits.release_inputs(config, self.base)
        self.assertEqual((provenance.name, table), (self.provenance.name, self.resource))

    def test_a_note_does_not_change_how_a_queue_is_read(self) -> None:
        self.run_it(DictionaryChooser())
        (queue,) = self.resource.glob("review-queue-*.tsv")
        header, row = (line.split("\t") for line in queue.read_text(encoding="utf-8").splitlines())
        cells = dict(zip(header, row)) | {"review_decision": "accept", "curator": "C", "curated_at": "2027-01-02"}
        for quoting, note in ((csv.QUOTE_NONE, '"[from the source]"'), (csv.QUOTE_NONE, '"Yes"/"" (blank)'),
                              (csv.QUOTE_MINIMAL, "a note"), (csv.QUOTE_MINIMAL, "blank")):
            if note == "blank":  # no JSON cell to tell by
                cells |= {"candidates": "[]", "probabilities": ""}
            with queue.open("w", encoding="utf-8", newline="") as handle:
                out = csv.writer(handle, delimiter="\t", quoting=quoting, quotechar=None if quoting else '"',
                                 lineterminator="\n")
                out.writerows([header, [(cells | {"curator_notes": note}).get(c, "") for c in header]])
            (decision,) = promotion.read_reviewed_queue(queue)
            self.assertEqual(decision.proposal.trait_label, '"type 2" diabetes, self-reported')

    def test_vectors_that_are_not_the_pinned_build_are_refused(self) -> None:
        self.declare(build_id="blake2b:other")
        with self.assertRaisesRegex(map_traits.MapTraitsError, "not the pinned build"):
            self.run_it(DictionaryChooser())

    def test_an_edited_frozen_table_is_refused(self) -> None:
        with (self.base / "snap.source-metadata.tsv").open("a", encoding="utf-8") as handle:
            handle.write("\t".join(("A10", "gout", "", "", "", "")) + "\n")
        with self.assertRaisesRegex(map_traits.MapTraitsError, "edited after the freeze"):
            map_traits.labels_to_assess(self.provenance, self.resource)


class ForkedShortlistsTest(unittest.TestCase):
    def test_a_call_in_a_fork_returns_its_result_and_leaves_no_threads(self) -> None:
        threads = len(os.listdir("/proc/self/task"))
        self.assertEqual(round_mod._in_a_fork(lambda: {"a": [("EFO:1", 0.5)]}), {"a": [("EFO:1", 0.5)]})
        self.assertEqual(threading.active_count(), 1)
        # A joined thread leaves the kernel's list a moment later; a fork may end idle BLAS ones.
        deadline = time.monotonic() + 5
        while len(os.listdir("/proc/self/task")) > threads and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertLessEqual(len(os.listdir("/proc/self/task")), threads)

    def test_a_process_that_dies_is_an_error(self) -> None:
        with self.assertRaisesRegex(round_mod.RoundStateError, "died"):
            round_mod._in_a_fork(lambda: os._exit(137))

    def test_several_processes_give_the_serial_result_in_order(self) -> None:
        items = list(range(200))
        self.assertEqual(round_mod._map_forked(lambda n: [n, n * n], items, 4), [[n, n * n] for n in items])


if __name__ == "__main__":
    unittest.main()
