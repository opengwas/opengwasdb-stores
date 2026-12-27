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
    }]}), encoding="utf-8")
    return path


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


if __name__ == "__main__":
    unittest.main()
