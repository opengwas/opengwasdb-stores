#!/usr/bin/env python3
"""Release configs resolve under the settings digests they had before #557's `resolver` block.

The digests below are literals, computed by the base code (opengwasdb-stores
199f3ff3, from `git archive`, before the block existed), not by the code under
test. A config without the block must keep its digest, so it finds the
checkpoint its records were resolved into.

``FIXED_IDENTITY`` digests are taken with the engine's identity replaced by a
fixed value, so they survive an engine pin move. The real digest of FinnGen R13
full is pinned as well, under the engine it was computed with (0.33.0). Last,
OGS-00011's release config: its 0.3.0 records were resolved by opengwasdb 0.14.1
(checkpoint `79e2d2c3…`), and since the owner's review of 27 December 2026 (#643)
it resolves with the pinned engine under the same settings, which its receipt
reads back to by formula 2.

Each digest reads files under /data; a host without them skips that case.

Run from the repository root:
    python3 tests/release-config/test_resolver_settings_digests.py
"""

from __future__ import annotations

import json
import gzip
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from manifest_generation import candidate_workflow
from manifest_generation.candidate_workflow import (
    load_candidate_configuration,
    release_checkpoint_digest,
    resolver_settings,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
GENERATORS = REPO_ROOT / "resources" / "generators"

FIXED_IDENTITY = ("0.0.0-pinned", "0" * 64)
#: Computed by 199f3ff3's resolver_settings_digest under FIXED_IDENTITY.
BASE_DIGESTS_FIXED_IDENTITY = {
    "finngen-r13/release-r13-full.yaml": "62e571afdeb90b75ece54db60cab5e8a0f06a112b3066b1d4bb50e5f867a7af1",
    "ukb-b/release-full.yaml": "0d2f047c9efc665e73ed006d3c23ae51e2090f93907aa0d730b82f42c71201ae",
    "gwas-catalog-ragged/release-chen-2023-european.yaml": "7cdcb07d65eda43ab9603ae9790cc40ff1750c860b3c9896655919f506e35bff",
}
#: 199f3ff3's real digest of FinnGen R13 full under opengwasdb 0.33.0.
FINNGEN_R13_FULL_ENGINE = ("0.33.0", "75dbbb7d47104efee3b512cc0372800ac7e017400eae8077aa8564c659960655")
FINNGEN_R13_FULL_DIGEST = "425bc15441cfa1f1cff4824d34d43cdd8227728ec8751f1188775fdbbdf7b840"
#: OGS-00011's 0.3.0 resolution (#478), by formula 1 under opengwasdb 0.14.1 (#557).
OGS_00011_DIGEST = "79e2d2c326fd2388d47e3d78a48b2505604f78137ae3a2379f89203da2f4079a"
#: The same settings by formula 2 (settings and file contents only, ADR 0045 §1, 27 Dec 2026).
OGS_00011_SETTINGS = "8d99227262de4e58f5a68fd14cff8867895bdcdcb3c2252c4380f8f1a780be89"
OGS_00011_RESOLVER = Path("/data/opengwasdb/work/refresh-491/stores/.pixi/envs/default/bin/opengwasdb")
#: The build OGS-00011's receipt records.
OGS_00011_BUILD = ("0.14.1", "f979c110ca9fa31736341b1d32274e5f8c7eac14a8649c36aaeb06595f11d478")
#: The build the owner's review of 27 December 2026 names beside it (docs/data/reviewed-resolvers.json).
REVIEWED_PIN = ("0.45.0", "0ce2301f9ebb5d5fb4e692d411e2968598626fcb6eac78ff2e68f1fc2b8a6cae")


def _files_present(config) -> list[str]:
    """The files the resolver settings name that this host lacks."""
    settings = resolver_settings(config)
    flags = {"--ancestry-reference", "--ancestry-groups", "--extraction-panel", "--variant-reference"}
    return [value for flag, value in zip(settings, settings[1:]) if flag in flags and not Path(value).is_file()]


class SettingsDigestCompatibilityTests(unittest.TestCase):
    def _config(self, relative: str):
        config = load_candidate_configuration(GENERATORS / relative, REPO_ROOT)
        missing = _files_present(config)
        if missing:
            self.skipTest(f"host lacks {missing[0]}")
        return config

    def test_configs_without_the_block_keep_their_base_digests(self) -> None:
        for relative, expected in BASE_DIGESTS_FIXED_IDENTITY.items():
            with self.subTest(config=relative):
                config = self._config(relative)
                self.assertIsNone(config.base.resolver)
                with mock.patch.object(
                    candidate_workflow, "_opengwasdb_tool_identity", return_value=FIXED_IDENTITY
                ):
                    self.assertEqual(release_checkpoint_digest(config), expected)

    def test_the_east_asian_and_african_hybrids_resolve_against_their_marked_format_1_axes(self) -> None:
        # Left to the build's CPRA list (format 2), the pinned resolver refuses an Increment's
        # Analysis before it scans a row; so does the unmarked list their 0.3.0 records read (#643).
        from opengwasdb.variants.reference import REFERENCE_FIRST_MARKER

        for ancestry, axis in (("eas", "EAS"), ("afr", "AFR")):
            with self.subTest(ancestry=ancestry):
                config = self._config(f"gwas-catalog-{ancestry}-hybrid/release-{ancestry}-hybrid-full.yaml")
                expected = f"/data/opengwasdb/reference/gnomad-v4-common-hg38-v2/{axis}-variants.txt.gz"
                self.assertEqual(config.base.resolver.variant_reference, expected)
                self.assertIsNone(config.base.resolver.executable)
                settings = resolver_settings(config)
                self.assertEqual(settings[settings.index("--variant-reference") + 1], expected)
                with gzip.open(expected, "rt") as handle:
                    self.assertEqual(handle.readline(), REFERENCE_FIRST_MARKER)

    def test_finngen_r13_full_keeps_its_real_digest_under_its_engine(self) -> None:
        if candidate_workflow._opengwasdb_tool_identity() != FINNGEN_R13_FULL_ENGINE:
            self.skipTest("the installed engine is not the one the literal digest was computed under")
        config = self._config("finngen-r13/release-r13-full.yaml")
        self.assertEqual(release_checkpoint_digest(config), FINNGEN_R13_FULL_DIGEST)

    def test_ogs_00011_resolves_with_the_pinned_engine_under_its_receipts_settings(self) -> None:
        config = self._config("gwas-catalog-eur-hybrid/release-eur-hybrid-full.yaml")
        self.assertIsNone(config.base.resolver.executable)
        self.assertEqual(candidate_workflow.resolver_executable(config), candidate_workflow.DEFAULT_RESOLVER_BIN)
        self.assertEqual(candidate_workflow.release_settings_digest(config), OGS_00011_SETTINGS)

    def test_the_reviewed_builds_agree_and_any_other_build_is_refused(self) -> None:
        """The review of OGS-00011's build lets exactly the builds it names move, whatever engine is installed.

        Fixtures, not the installed engine: a routine pin move must not fail this suite (AGENTS.md,
        #643 final review). An Increment resolved by an unreviewed build is still refused live, when
        it is resolved (``phase-b-candidate/shared-hybrid``'s moved-build tests).
        """
        from manifest_generation import resolution_agreement

        review = resolution_agreement.build_review(OGS_00011_BUILD, REVIEWED_PIN, what="OGS-00011")
        self.assertEqual((review["from"]["opengwasdb_version"], review["to"]["opengwasdb_version"]),
                         ("0.14.1", "0.45.0"))
        self.assertIsNone(resolution_agreement.build_review(OGS_00011_BUILD, OGS_00011_BUILD, what="OGS-00011"))
        # A later engine whose resolve module has the same checksum is another build (the review's not_covered).
        for unreviewed in (("0.46.0", REVIEWED_PIN[1]), ("0.45.0", "f" * 64)):
            with self.subTest(build=unreviewed), self.assertRaises(resolution_agreement.AgreementError) as caught:
                resolution_agreement.build_review(OGS_00011_BUILD, unreviewed, what="OGS-00011")
            self.assertIn(f"opengwasdb {unreviewed[0]}", str(caught.exception))
        # The installed engine plays no part: an unreviewed pin leaves both answers as they are.
        with mock.patch.object(candidate_workflow, "_opengwasdb_tool_identity", return_value=("0.46.0", "e" * 64)):
            self.assertEqual(resolution_agreement.build_review(OGS_00011_BUILD, REVIEWED_PIN, what="OGS-00011"),
                             review)


#: OGS-00011's registered receipt, which stores 79e2d2c3... by formula 1 (settings and build).
OGS_00011_RECEIPT = Path("/data/opengwasdb/work/ogs00011-557-20261204/OGS-00011/resolver/resolution_receipt.json")


class SettingsFormulaTests(unittest.TestCase):
    """The settings digest no longer binds the build; old receipts keep theirs (ADR 0045 §1, 27 Dec 2026)."""

    def test_ogs_00011s_receipt_still_verifies_by_its_own_formula_without_its_install(self) -> None:
        if not OGS_00011_RECEIPT.is_file():
            self.skipTest(f"host lacks {OGS_00011_RECEIPT}")
        receipt = json.loads(OGS_00011_RECEIPT.read_text(encoding="utf-8"))
        self.assertEqual(receipt["resolver"]["settings_digest"], OGS_00011_DIGEST)
        self.assertNotIn("settings_formula", receipt["resolver"])
        config = load_candidate_configuration(GENERATORS / "gwas-catalog-eur-hybrid/release-eur-hybrid-full.yaml", REPO_ROOT)
        missing = _files_present(config)
        if missing:
            self.skipTest(f"host lacks {missing[0]}")
        # The install the config declares is deleted: formula 1 takes the build the receipt records.
        self.assertFalse(OGS_00011_RESOLVER.is_file())
        self.assertIsNone(candidate_workflow.receipt_settings_difference(receipt, config))
        changed = replace(config, ancestry_block={**config.ancestry_block, "maf_floor": 0.02})
        self.assertIn("are not the ones it was resolved under",
                      candidate_workflow.receipt_settings_difference(receipt, changed) or "")

    def test_the_settings_digest_does_not_change_with_the_build(self) -> None:
        config = load_candidate_configuration(GENERATORS / "finngen-r13/release-r13-full.yaml", REPO_ROOT)
        if _files_present(config):
            self.skipTest("host lacks a settings file")
        digests = set()
        for identity in (FIXED_IDENTITY, FINNGEN_R13_FULL_ENGINE):
            with mock.patch.object(candidate_workflow, "_opengwasdb_tool_identity", return_value=identity):
                digests.add((candidate_workflow.release_settings_digest(config), release_checkpoint_digest(config)))
        self.assertEqual(len({settings for settings, _ in digests}), 1)
        self.assertEqual(len({checkpoint for _, checkpoint in digests}), 2)


if __name__ == "__main__":
    unittest.main()
