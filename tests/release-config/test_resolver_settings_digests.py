#!/usr/bin/env python3
"""Release configs resolve under the settings digests they had before #557's `resolver` block.

The digests below are literals, computed by the base code (opengwasdb-stores
199f3ff3, from `git archive`, before the block existed), not by the code under
test. A config without the block must keep its digest, so it finds the
checkpoint its records were resolved into.

``FIXED_IDENTITY`` digests are taken with the engine's identity replaced by a
fixed value, so they survive an engine pin move. The real digest of FinnGen R13
full is pinned as well, under the engine it was computed with (0.33.0). Last,
OGS-00011's release config, which declares opengwasdb 0.14.1 through the
block, must route to its 0.3.0 checkpoint `79e2d2c3…`.

Each digest reads files under /data; a host without them skips that case.

Run from the repository root:
    python3 tests/release-config/test_resolver_settings_digests.py
"""

from __future__ import annotations

import json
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
    "gwas-catalog-eas-hybrid/release-eas-hybrid-full.yaml": "213f7672ba34cc1ebf8c8411b30e8ba764232706d1919bbe836ba13e6f64059d",
    "ukb-b/release-full.yaml": "0d2f047c9efc665e73ed006d3c23ae51e2090f93907aa0d730b82f42c71201ae",
    "gwas-catalog-ragged/release-chen-2023-european.yaml": "7cdcb07d65eda43ab9603ae9790cc40ff1750c860b3c9896655919f506e35bff",
}
#: 199f3ff3's real digest of FinnGen R13 full under opengwasdb 0.33.0.
FINNGEN_R13_FULL_ENGINE = ("0.33.0", "75dbbb7d47104efee3b512cc0372800ac7e017400eae8077aa8564c659960655")
FINNGEN_R13_FULL_DIGEST = "425bc15441cfa1f1cff4824d34d43cdd8227728ec8751f1188775fdbbdf7b840"
#: OGS-00011's 0.3.0 resolution (#478), routed to through the `resolver` block (#557).
OGS_00011_DIGEST = "79e2d2c326fd2388d47e3d78a48b2505604f78137ae3a2379f89203da2f4079a"
OGS_00011_RESOLVER = Path("/data/opengwasdb/work/refresh-491/stores/.pixi/envs/default/bin/opengwasdb")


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

    def test_finngen_r13_full_keeps_its_real_digest_under_its_engine(self) -> None:
        if candidate_workflow._opengwasdb_tool_identity() != FINNGEN_R13_FULL_ENGINE:
            self.skipTest("the installed engine is not the one the literal digest was computed under")
        config = self._config("finngen-r13/release-r13-full.yaml")
        self.assertEqual(release_checkpoint_digest(config), FINNGEN_R13_FULL_DIGEST)

    def test_ogs_00011_routes_to_its_0_3_0_checkpoint_through_the_block(self) -> None:
        if not OGS_00011_RESOLVER.is_file():
            self.skipTest(f"host lacks {OGS_00011_RESOLVER}")
        config = self._config("gwas-catalog-eur-hybrid/release-eur-hybrid-full.yaml")
        self.assertEqual(release_checkpoint_digest(config), OGS_00011_DIGEST)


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
