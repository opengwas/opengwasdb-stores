"""Each Release Status and each LD Store status says what it means, in one place a reader can import.

og-dev-hub draws the Stores page from installed `ogstores` and `ld_registry`, and explains the
statuses on it. The words are this repository's, so they live beside the vocabularies they
explain, and a status added without its meaning fails here.
"""

from __future__ import annotations

import unittest

from ld_registry import record
from ogstores import bundle


class ReleaseStatusMeaningsTest(unittest.TestCase):
    def test_every_release_status_has_a_meaning_and_nothing_else_does(self) -> None:
        self.assertEqual(set(bundle.RELEASE_STATUS_MEANINGS), bundle.VALID_STATUSES)

    def test_the_meanings_follow_the_lifecycle(self) -> None:
        """In the order a release moves through, from `candidate` to `withdrawn` (store-release-workflow §Status lifecycle)."""
        self.assertEqual(list(bundle.RELEASE_STATUS_MEANINGS),
                         ["candidate", "accepted", "built", "validated", "superseded", "withdrawn"])

    def test_each_meaning_is_a_sentence(self) -> None:
        for status, meaning in bundle.RELEASE_STATUS_MEANINGS.items():
            with self.subTest(status=status):
                self.assertTrue(meaning[:1].isupper() and meaning.endswith("."), meaning)


class LdStoreStatusMeaningsTest(unittest.TestCase):
    def test_every_ld_store_status_has_a_meaning_in_the_registry_s_order(self) -> None:
        self.assertEqual(tuple(record.STATUS_MEANINGS), record.STATUSES)

    def test_each_meaning_is_a_sentence(self) -> None:
        for status, meaning in record.STATUS_MEANINGS.items():
            with self.subTest(status=status):
                self.assertTrue(meaning[:1].isupper() and meaning.endswith("."), meaning)


if __name__ == "__main__":
    unittest.main()
