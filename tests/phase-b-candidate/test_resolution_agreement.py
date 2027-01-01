"""The one check every route holds an Increment's receipts to (``manifest_generation.resolution_agreement``).

ADR 0045 §1 (with the owner's 27 December 2026 amendment) and ADR 0046 §1, §2. Generation,
``emit --increment`` and ``bundle-check`` call it; the end-to-end routes are in
``tests/phase-b-candidate/test_shared_hybrid.py``. Here, the receipt-level rules on their own:
reading a receipt's settings back by its own formula, reading a receipt by its recorded bytes,
and comparing settings, admission policy, collection and build.
"""

from __future__ import annotations

import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from manifest_generation import resolution_agreement as agreement

OLD = ("1.0.0", "1" * 64)
NEW = ("2.0.0", "2" * 64)


def _receipt(root: Path, *, collection: str = "gwas-catalog-ssf", build=OLD, formula: int = 1,
             tau: str = "0.5") -> dict:
    """A receipt laid out as the resolve stage writes one, its settings digest computed by ``formula``."""
    reference, groups = root / "ref_freqs.tsv.gz", root / "ancestry_groups.tsv"
    argv = ["/env/bin/opengwasdb", "resolve-analyses", "/work/analyses.tsv", "/area/checkpoint/x",
            "--ancestry-reference", str(reference), "--ancestry-groups", str(groups),
            "--reference-build", "GRCh38", "--maf-floor", "0.01", "--tau", tau, "--delta", "0.2",
            "--n-workers", "32", "--resume"]
    contract = {
        "maf_floor": 0.01, "gates": {"tau": float(tau), "delta": 0.2},
        "ancestry_reference": str(reference), "ancestry_reference_sha256": "a" * 64,
        "ancestry_groups": str(groups), "ancestry_groups_sha256": "b" * 64,
        "opengwasdb_version": build[0], "opengwasdb_resolver_sha256": build[1],
    }
    receipt = {"resolver": {"argv": argv, "settings_formula": formula}, "contract": contract,
               "resolution_area": f"/resolution/{collection}"}
    if formula == 1:
        receipt["resolver"].pop("settings_formula")
    settings = agreement.receipt_settings(receipt)
    files = agreement.receipt_setting_files(receipt, settings)
    receipt["resolver"]["settings_digest"] = agreement.settings_digest(
        settings, files, build if formula == 1 else None)
    return receipt


def _review(path: Path, *builds) -> Path:
    path.write_text(json.dumps({"schema": agreement.REVIEWED_RESOLVERS_SCHEMA, "reviews": [{
        "builds": [{"opengwasdb_version": v, "opengwasdb_resolver_sha256": s, "opengwasdb_commit": c * 40}
                   for (v, s), c in zip(builds, "ab")],
        "reviewed": "fixture", "evidence": ["fixture"], "not_covered": ["fixture"], "recorded": "2026-12-27",
        "confirmed": dict(CONFIRMED),
    }]}), encoding="utf-8")
    return path


#: How a review is marked as the owner's: who confirmed it, when, and the public record where.
CONFIRMED = {"by": "explodecomputer", "at": "2026-12-27",
             "where": "https://github.com/opengwas/opengwasdb-stores/issues/643#issuecomment-8128429638"}


class ReadBackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_both_formulas_read_back_from_the_receipt_alone(self) -> None:
        for formula in (1, 2):
            with self.subTest(formula=formula):
                settings, files = agreement.read_back(_receipt(self.root, formula=formula))
                self.assertEqual(settings[:2], ["--ancestry-reference", str(self.root / "ref_freqs.tsv.gz")])
                self.assertNotIn("--n-workers", settings)
                self.assertNotIn("--resume", settings)
                self.assertEqual(sorted(files.values()), ["a" * 64, "b" * 64])

    def test_a_stored_digest_its_argv_does_not_give_is_refused(self) -> None:
        receipt = _receipt(self.root)
        receipt["resolver"]["argv"][receipt["resolver"]["argv"].index("--tau") + 1] = "0.4"
        with self.assertRaisesRegex(agreement.AgreementError, "but its own argv and contract give"):
            agreement.read_back(receipt)

    def test_a_settings_file_whose_checksum_is_not_recorded_is_refused(self) -> None:
        receipt = _receipt(self.root)
        del receipt["contract"]["ancestry_groups_sha256"]
        with self.assertRaisesRegex(agreement.AgreementError, r"\(--ancestry-groups\), whose checksum"):
            agreement.read_back(receipt)


class ReviewedVariantReferenceTests(unittest.TestCase):
    """A receipt older than the variant list's checksum, and the one review that moves build and list."""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.before = {"path": "/reference/old/EAS.txt.gz", "sha256": "c" * 64}
        self.after = {"path": "/reference/new/EAS.txt.gz", "sha256": "d" * 64}
        self.destination = self.receipt(self.before, OLD, formula=1)
        contract = self.destination["contract"]
        del contract["resolver_variant_reference"], contract["resolver_variant_reference_sha256"]
        self.reviews = self.write_reviews({"from": self.before, "to": self.after})

    def receipt(self, reference: dict, build: tuple, *, formula: int = 2, tau: str = "0.5") -> dict:
        receipt = _receipt(self.root, build=build, formula=formula, tau=tau)
        receipt["resolver"]["argv"][4:4] = ["--variant-reference", reference["path"]]
        receipt["contract"] |= {"resolver_variant_reference": reference["path"],
                                "resolver_variant_reference_sha256": reference["sha256"]}
        settings = agreement.receipt_settings(receipt)
        receipt["resolver"]["settings_digest"] = agreement.settings_digest(
            settings, agreement.receipt_setting_files(receipt, settings), build if formula == 1 else None)
        return receipt

    def write_reviews(self, moved: dict | None, *, build_only_first: bool = False, builds=(OLD, NEW)) -> Path:
        path = _review(self.root / "reviews.json", *builds)
        document = json.loads(path.read_text(encoding="utf-8"))
        if moved is not None:
            plain = dict(document["reviews"][0])
            document["reviews"][0]["variant_reference"] = moved
            if build_only_first:
                document["reviews"].insert(0, plain)
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def review(self, moves_list: bool = True) -> dict | None:
        return agreement.build_review(OLD, NEW, what="the Store", path=self.reviews,
                                      lists=(self.before["path"], self.after["path"]) if moves_list else None)

    def errors(self, receipt: dict, moves_list: bool = True) -> list[str]:
        review = self.review(moves_list)
        return agreement.agreement_errors({}, self.destination, [("the receipt", receipt)], declared_review=review,
                                          reviews_path=self.reviews)[0]

    def test_the_review_moves_the_list_and_nothing_else(self) -> None:
        original = copy.deepcopy(self.destination)
        self.assertEqual(self.errors(self.receipt(self.after, NEW)), [])
        self.assertEqual(self.destination, original)
        self.assertRegex("; ".join(self.errors(self.receipt(self.after, NEW, tau="0.4"))), "--tau 0.4")
        other = {"path": self.after["path"], "sha256": "e" * 64}
        self.assertRegex("; ".join(self.errors(self.receipt(other, NEW))), "other settings than the Store")

    def test_without_it_the_store_takes_no_increment(self) -> None:
        self.reviews = self.write_reviews(None)
        self.assertRegex(self.errors(self.receipt(self.after, NEW), moves_list=False)[0], "no reviewed comparison .* moves")
        self.assertRegex(self.errors(self.receipt(self.before, NEW), moves_list=False)[0], "whose checksum")

    def test_the_review_declared_is_the_one_that_moves_the_list(self) -> None:
        self.reviews = self.write_reviews({"from": self.before, "to": self.after}, build_only_first=True)
        self.assertEqual(self.errors(self.receipt(self.after, NEW)), [])
        self.assertRegex("; ".join(self.errors(self.receipt(self.after, NEW), moves_list=False)), "declares build_review")

    def test_a_review_moves_the_list_one_way_and_for_every_receipt(self) -> None:
        self.reviews = self.write_reviews({"from": self.before, "to": self.after}, builds=(NEW, OLD))
        with self.assertRaisesRegex(agreement.AgreementError, "moves"):
            self.review()
        self.reviews = self.write_reviews({"from": self.before, "to": self.after})
        # The Store's receipt with and without its list's checksum: a second receipt of the old build and
        # list agrees with the first by itself, and still may not share an Increment with a moved one.
        for destination in (self.destination, self.receipt(self.before, OLD)):
            new, old = ("new", self.receipt(self.after, NEW)), ("old", self.receipt(self.before, OLD))
            for receipts in ([new, old], [old, new]):
                with self.subTest(recorded="resolver_variant_reference" in destination["contract"], first=receipts[0][0]):
                    errors, _ = agreement.agreement_errors({}, destination, receipts, declared_review=self.review(),
                                                           reviews_path=self.reviews)
                    self.assertRegex("; ".join(errors), "one build against one variant list, and these differ")

    def test_two_stores_of_one_build_have_a_list_and_a_review_each(self) -> None:
        other = {end: {"path": f"/reference/{end}/AFR.txt.gz", "sha256": "e" * 64} for end in ("from", "to")}
        document = json.loads(self.reviews.read_text(encoding="utf-8"))
        document["reviews"].insert(0, {**document["reviews"][0], "variant_reference": other})
        self.reviews.write_text(json.dumps(document), encoding="utf-8")
        self.assertEqual(self.errors(self.receipt(self.after, NEW)), [])

    def test_a_path_two_flags_name_has_one_checksum(self) -> None:
        receipt = self.receipt(self.before, OLD, formula=1)
        receipt["resolver"]["argv"] += ["--extraction-panel", self.before["path"]]
        receipt["contract"] |= {"extraction_panel": self.before["path"], "extraction_panel_sha256": "9" * 64}
        with self.assertRaisesRegex(agreement.AgreementError, "records two checksums for it"):
            agreement.receipt_setting_files(receipt, agreement.receipt_settings(receipt))

    def test_the_list_the_review_says_the_store_had_is_proven_by_the_stored_digest(self) -> None:
        self.reviews = self.write_reviews({"from": {**self.before, "sha256": "f" * 64}, "to": self.after})
        self.assertRegex(self.errors(self.receipt(self.after, NEW))[0], "but its own argv and contract give")

    def test_a_move_not_stated_whole_is_refused(self) -> None:
        self.reviews = self.write_reviews({"from": self.before})
        with self.assertRaisesRegex(agreement.AgreementError, "does not state exactly 'from' and 'to'"):
            agreement.reviewed_agreements(self.reviews)


class ReadReceiptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.area = self.root / "resolution" / "gwas-catalog-ssf"
        self.data = json.dumps({"resolution_area": str(self.area), "x": 1}).encode()
        self.sha256 = hashlib.sha256(self.data).hexdigest()
        self.path = self.root / "work" / "resolution_receipt.json"
        self.path.parent.mkdir()
        self.path.write_bytes(self.data)

    def test_the_file_at_the_path_while_it_holds_the_recorded_bytes(self) -> None:
        self.assertEqual(agreement.locate_receipt(self.path, self.sha256), (self.path, json.loads(self.data)))

    def test_the_copy_kept_by_content_once_the_path_is_rewritten(self) -> None:
        kept = self.area / "evidence" / f"{self.sha256}.json"
        kept.parent.mkdir(parents=True)
        kept.write_bytes(self.data)
        self.path.write_text(json.dumps({"resolution_area": str(self.area), "x": 2}), encoding="utf-8")
        self.assertEqual(agreement.locate_receipt(self.path, self.sha256)[0], kept)
        self.path.unlink()
        self.assertEqual(agreement.locate_receipt(self.path, self.sha256, areas=[self.area])[0], kept)

    def test_no_copy_with_the_recorded_bytes_is_refused(self) -> None:
        self.path.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(agreement.AgreementError, "holds other bytes than its recorded sha256"):
            agreement.read_receipt(self.path, self.sha256)
        with self.assertRaisesRegex(agreement.AgreementError, "recorded without its sha256"):
            agreement.read_receipt(self.path, None)


class AgreementTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = _receipt(self.root)
        self.release: dict = {}
        self.no_reviews = _review(self.root / "none.json", ("9", "9"), ("8", "8"))

    def errors(self, *receipts, release=None, declared=None, reviews=None):
        return agreement.agreement_errors(
            self.release if release is None else release, self.store,
            [(f"receipt {i}", r) for i, r in enumerate(receipts)], declared_review=declared,
            reviews_path=reviews or self.no_reviews)

    def test_the_same_settings_and_build_agree(self) -> None:
        self.assertEqual(self.errors(copy.deepcopy(self.store)), ([], None))

    def test_another_setting_is_named(self) -> None:
        found, _ = self.errors(_receipt(self.root, tau="0.4"))
        self.assertTrue(any("other settings than the Store (--tau 0.4 (the Store: 0.5))" in e for e in found), found)
        self.assertTrue(any("gates is" in e for e in found), found)

    def test_a_store_that_is_not_shared_takes_only_its_own_collection(self) -> None:
        found, _ = self.errors(_receipt(self.root, collection="opengwas-ieu-ab"))
        self.assertTrue(any("takes rows only from its own, 'gwas-catalog-ssf'" in e for e in found), found)
        shared = {"shared_hybrid": {"ancestry": "EUR", "policy_digest": "d" * 64}}
        other = _receipt(self.root, collection="opengwas-ieu-ab")
        other["contract"]["shared_policy_digest"] = "d" * 64
        self.assertEqual(self.errors(other, release=shared)[0], [])

    def test_a_shared_store_pins_its_policy(self) -> None:
        shared = {"shared_hybrid": {"ancestry": "EUR", "policy_digest": "d" * 64}}
        other = copy.deepcopy(self.store)
        other["contract"]["shared_policy_digest"] = "e" * 64
        found, _ = self.errors(other, release=shared)
        self.assertTrue(any(f"not the {'d' * 64} the Store pins" in e for e in found), found)
        found, _ = self.errors(other, release={"shared_hybrid": {"ancestry": "EUR"}})
        self.assertTrue(any("pins the admission policy its rows met" in e for e in found), found)

    def test_a_build_moves_only_under_a_review_the_increment_declares(self) -> None:
        moved = _receipt(self.root, build=NEW, formula=2)
        found, _ = self.errors(moved)
        self.assertTrue(any("no reviewed comparison" in e and "opengwasdb 2.0.0" in e for e in found), found)
        reviews = _review(self.root / "reviews.json", OLD, NEW)
        found, review = self.errors(moved, reviews=reviews)
        self.assertTrue(any("declares no resolver.build_review" in e for e in found), found)
        self.assertEqual(self.errors(moved, reviews=reviews, declared=review), ([], review))
        found, _ = self.errors(moved, reviews=reviews, declared={**review, "recorded": "2026-01-01"})
        self.assertTrue(any("but the review naming its builds is" in e for e in found), found)
        # A moved build with its review gone is refused for that, not for declaring one.
        found, _ = self.errors(moved, declared=review)
        self.assertEqual(len(found), 1, found)
        self.assertIn("no reviewed comparison", found[0])
        found, _ = self.errors(copy.deepcopy(self.store), declared=review)
        self.assertEqual(found, ["the Increment declares a resolver.build_review, but no receipt behind it moves the build"])


class ReviewedResolversTests(unittest.TestCase):
    """The reviewed comparisons a build may move under (ADR 0045 §1): only confirmed ones take effect, and a
    review appended later never shadows one an Increment already recorded."""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_a_review_not_marked_as_confirmed_is_refused(self) -> None:
        path = _review(self.root / "reviews.json", OLD, NEW)
        document = json.loads(path.read_text())
        for name, confirmed in {"absent": None, "empty": {}, "no where": {**CONFIRMED, "where": ""},
                                "not a public link": {**CONFIRMED, "where": "/data/notes.md"},
                                "no one": {**CONFIRMED, "by": " "}, "not a date": {**CONFIRMED, "at": "today"},
                                "an extra key": {**CONFIRMED, "draft": True}}.items():
            with self.subTest(confirmed=name):
                review = dict(document["reviews"][0])
                review.pop("confirmed")
                if confirmed is not None:
                    review["confirmed"] = confirmed
                path.write_text(json.dumps({**document, "reviews": [review]}), encoding="utf-8")
                with self.assertRaisesRegex(agreement.AgreementError, "confirmed"):
                    agreement.build_review(OLD, NEW, what="the Store", path=path)

    def test_the_confirmation_is_not_part_of_what_an_increment_records(self) -> None:
        path = _review(self.root / "reviews.json", OLD, NEW)
        review = json.loads(path.read_text())["reviews"][0]
        bare = {key: value for key, value in review.items() if key != "confirmed"}
        self.assertEqual(agreement.review_sha256(review), agreement.review_sha256(bare))

    def test_the_owners_reviews_keep_the_recorded_review_and_cover_the_new_pairs(self) -> None:
        old = ("0.14.1", "f979c110ca9fa31736341b1d32274e5f8c7eac14a8649c36aaeb06595f11d478")
        mid = ("0.45.0", "0ce2301f9ebb5d5fb4e692d411e2968598626fcb6eac78ff2e68f1fc2b8a6cae")
        new = ("0.47.0", "0ce2301f9ebb5d5fb4e692d411e2968598626fcb6eac78ff2e68f1fc2b8a6cae")
        # OGS-00011's staged Increment 0001 recorded this review, 0.14.1 to 0.45.0, before 0.47.0 was reviewed.
        recorded = agreement.build_review(old, mid, what="OGS-00011")
        self.assertEqual(recorded["sha256"], "f8d88a927ce6f2a6a0961304465f9f5bf1b1929b7064fe66ee9479bca6145815")
        moved = agreement.build_review(old, new, what="OGS-00011")
        self.assertNotEqual(moved["sha256"], recorded["sha256"])
        for review in agreement.reviewed_agreements():
            named = {b["opengwasdb_version"] for b in review["builds"]}
            if "0.47.0" in named:
                self.assertEqual(len(named), 2, "a review of 0.47.0 names only the new pair")


if __name__ == "__main__":
    unittest.main()
