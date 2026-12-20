#!/usr/bin/env python3
"""Validation Record shape tests (issue #135).

Two incompatible Validation Record shapes used to coexist: the pre-seam record
written by the deleted `build-store.py` adapters, and the shape `register`
writes (issue #119). Issue #135 migrates the remainder onto the register shape
so the registry has one format.

This suite asserts the container migration:

  1. Every committed record carries the register-written keys: `validator`,
     `build_environment`, `observed`, `checks`, `reports`, `warnings`,
     `errors`.
  2. No record names a deleted generator adapter (`build-store.py`) as its
     validator; every record names `opengwasdb validate`, and its version is
     the `opengwasdb` revision the record's build_environment records.
  3. The records rebuilt and registered through the workflow keep their
     observed measurements exactly: OGS-00001..3, OGS-00001 and OGS-00002
     again since issue #348 rebuilt and re-completed them at format 0.2.0, and
     OGS-00005 since issue #195 rebuilt and re-registered it with `pixi run release --config
     force=1`, and OGS-00006 twice through issue #332: at format 0.2.0, then
     again at an opengwasdb that takes the bundle's declared Association
     Coverage as a build input, so the second rebuild is the first record here
     that carries the two coverage keys, and again when issue #224 rebuilt and
     re-completed it under its own id, and again at format 0.3.0 by issue #524, and then built
     fresh at format 0.4.0, Observed-Only, in the Artifact Root #602 switched to, where it
     replaced nothing. OGS-00007 joined them when issue #224's
     forced regions rebuild replaced its migrated record with `register`'s own
     output. The one correction to OGS-00001..3
     while they were format 0.1.0 Stores was their `format_version`, a Release
     Erratum (issue #195): `register` recorded its own fabricated default "1.0",
     and the true value is the "0.1.0" each Store's manifest then declared.
     OGS-00003, OGS-00004 and OGS-00005 were then rebuilt to format 0.2.2 by the
     forced runs of 17 and 18 Nov 2026 (issue #232, #197, #344), which replaced
     the format-0.1.0 Store each of them described, so their pins carry the null
     `format_version` `register` records when no step reports one. OGS-00004
     left the migrated group with that run. OGS-00003 was rebuilt again by
     #514's forced 0.3.0 runs of 25 Nov 2026, so its pin carries format 0.3.0
     and `has_rho` true; the same runs rebuilt OGS-00007 and rebuilt and
     self-completed OGS-00001 at format 0.3.0.
  4. No migrated record remains: OGS-00004 was the last one, and the forced
     rebuild of 18 Nov 2026 (issue #232) replaced it with `register`'s own
     output. A migrated record recorded every measurement it does not have as
     `null` rather than inventing one. OGS-00005, OGS-00006 and -- with issue
     #224's regions rebuild -- OGS-00007 were the others until a forced rebuild
     replaced their migrated record with `register`'s own output. Only the
     release-level verdict is carried, as `observed.validate_status`, because it
     is already recorded as the record's own `status`. Measurements live in the
     bundle's `sidecars/build_report.tsv`, but that describes a build the
     Validation Record did not observe and `register` never reads it, so
     promoting it into `observed` would launder a fact about a different run
     (issue #122). `MIGRATED` is kept, empty, so the two tests below still state
     what such a record must look like.
  5. `observed.validate_status` agrees with the record's own `status`, which is
     the only value the master list publishes (issue #124).
  6. A recorded `observed.format_version` is MAJOR.MINOR.PATCH, the only shape
     opengwasdb stamps (its ADR 0041). A two-component value such as "1.0" is
     never a version these Stores carry: it names a retired pre-reset encoding.
  7. `observed` carries every `OBSERVED_FIELDS` key, and beyond them only the
     keys `register` documents writing when they apply, with a documented value:
     `variant_reference` (issue #148, docs/release-metadata-schema.md), `resumed`
     (docs/spec/store-release-workflow.md), and the `rsid_conflicts` counts a
     Hybrid build reports (issue #225). A record from a recipe naming a variant
     reference, as OGS-00005's re-registration is, carries `variant_reference`
     legitimately. Any other extra key is not the register shape.
  8. `observed.completion_state` is the completion state of the Store the
     record's publication published, not the bundle's declaration (#307,
     ADR 0037): `observed_only` for a single-id release's build phase,
     `reference_completed` for its completion phase, and `reference_completed`
     for a two-id child. The records committed before it was written do not
     carry it and are not migrated.
  9. `observed.association_coverage`, `observed.reference_assembly` and the
     true `observed.n_associations` (#322) are the producing step's report or
     null, never a value read from the Store or derived from matrix cells. A
     record committed before #322 does not carry the two coverage keys and is
     not migrated; the first that does is OGS-00006's 23 Oct 2026 rebuild
     (#332), whose builder was given `signals_only`, the value the bundle
     declares (ADR 0040).

Run from the repository root:
    pixi run python tests/validation-record/test_validation_record.py
"""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

import yaml

REPO_ROOT: Path = Path(__file__).resolve().parents[2]

from ogstores import bundle as bundle_module
from ogstores.plan import BUILD_PHASE, COMPLETION_PHASE, plan
from ogstores.register import (
    BUILD_ENVIRONMENT_FIELDS,
    OBSERVED_FIELDS,
    VALIDATOR_NAME,
    harvest_observed_measurements,
)

STORES: tuple[str, ...] = tuple(f"OGS-{i:05d}" for i in range(1, 8))
# Rebuilt and re-registered through the release workflow's force path (#195,
# #332, #348, #224, #232, #514); their record is `register`'s own output and names the
# archived release. They are outside #566's priority set, so the root switch of
# #602 copied their Stores into /data/opengwasdb/stores-0.4.0 unchanged and their
# records still name the archive under the previous root.
REREGISTERED: tuple[str, ...] = (
    "OGS-00001", "OGS-00002", "OGS-00003", "OGS-00004", "OGS-00005",
    "OGS-00007",
)
# Built from source at format 0.4.0, Observed-Only, by #566's stage 1 in the
# Artifact Root that #602 made the repository's own (/data/opengwasdb/stores-0.4.0),
# then Reference-Completed there by #601: the completion phase replaced the
# Observed-Only Store of the same id (ADR 0037), so the record names that
# release's archive under the new root. OGS-00006 was in REREGISTERED until
# #602 (its 0.3.0 record named the 26 Nov 2026 archive), then a fresh 0.4.0
# build that replaced nothing until its completion was published on 10 Dec 2026.
COMPLETED_040: tuple[str, ...] = ("OGS-00006",)
# Empty since the forced rebuild of 18 Nov 2026 replaced OGS-00004's migrated
# record with `register`'s own output (#232).
MIGRATED: tuple[str, ...] = ()

# The observed keys `register` writes only when they apply, with the values each
# may take: `variant_reference` (issue #148, docs/release-metadata-schema.md)
# and `resumed` (docs/spec/store-release-workflow.md). Every other observed key
# is one of `OBSERVED_FIELDS`, which every record carries.
CONDITIONAL_OBSERVED_VALUES: dict[str, frozenset[object]] = {
    "variant_reference": frozenset({"provided", "extracted"}),
    "resumed": frozenset({True}),
}

# The conditional observed keys whose value is a block rather than a scalar, and
# the keys that block carries: the counts a Hybrid build's rsid harvest reports
# (issue #225), which a completion phase carries from its build phase because
# `complete-hybrid` reports none. The build's `sample` names variants, not a
# measurement, so `register` leaves it in the step record.
CONDITIONAL_OBSERVED_MAPPINGS: dict[str, tuple[str, ...]] = {
    "rsid_conflicts": ("policy", "n_keys", "n_variants"),
}

# The observed keys a later issue added. Each is in `OBSERVED_FIELDS`, so
# `register` writes it on every publication from that issue on, but the records
# committed before it were written by a `register` that did not know it. They
# are not migrated (#326 re-registers): the master list reports their bundle's
# declared completion state instead, and the catalog reads Coverage and
# assembly from a re-registered record. So a committed record may lack any of
# these and still be the register shape (issues #307, #322). The Store facts of
# #502 are written into the committed records once, by
# `ogstores.backfill_observed`, after #498 rewrites the Stores.
COMPLETION_STATE_FIELD = "completion_state"
POSTDATED_OBSERVED_FIELDS: frozenset[str] = frozenset(
    {
        COMPLETION_STATE_FIELD, "association_coverage", "reference_assembly", "has_hm3", "has_rho", "n_top_hits",
        "has_clumps", "n_loci_5e8", "n_unclumped_5e8",
        # #627: the release_id the publication published.
        "release_id",
    }
)
# The same for `build_environment`: `engines`, every engine a phase used and
# the steps each ran, is written from #410 on. A record committed before it
# names one engine only, as OGS-00011's does although its step records name
# three; the single fields keep their meaning, so it is not migrated.
POSTDATED_BUILD_ENVIRONMENT_FIELDS: frozenset[str] = frozenset({"engines"})
PUBLISHED_COMPLETION_STATES: frozenset[str] = frozenset(
    {"observed_only", "reference_completed"}
)

# The adapter ADR 0023 deleted. A Validation Record must never name it.
DELETED_ADAPTERS: tuple[str, ...] = ("build-store.py",)

# The only shape opengwasdb stamps a Store's format_version in (its ADR 0041).
FORMAT_VERSION_SHAPE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")

# Observed measurements of the records rebuilt through the workflow. Pinned so
# a later change that rewrites or drops them fails here.
#
# OGS-00003's pin was once its format-0.1.0 record, whose `n_associations` was
# the fabricated n_variants x n_analyses product (issue #122) and whose
# `format_version` was issue #195's correction of `register`'s own "1.0"
# default: the Store's manifest.json declared "0.1.0", the only format the
# opengwasdb revision that wrote it stamped. Both are Release Errata in its
# release.yaml. The forced rebuild of 17 Nov 2026 (#232) replaced that Store with
# one at format 0.2.2, and the #502 backfill of 24 Nov 2026 then recorded each
# Store's facts into its observed block: store_bytes from the Store on disk,
# has_hm3 from the Build Recipe, has_rho and n_top_hits null until
# opengwasdb#488. That is the one other way an accepted record's observed block
# may change (docs/release-metadata-schema.md, validation.yaml). The forced 0.3.0
# rebuild of 25 Nov 2026 (#514) replaced that Store in turn, so the pin is now
# `register`'s own record of that run: format 0.3.0, has_rho true, and n_top_hits
# still null, which `register` hard-codes until opengwasdb#488.
GOLDEN_OBSERVED: dict[str, dict[str, object]] = {
    # Rebuilt (OGS-00001) and re-completed (OGS-00002) at opengwasdb 0.3.2,
    # 44f25a96, and re-registered on 2 Nov 2026 (#348), so that OGS-00002 reads
    # the repaired HGDP+1kGP EUR panel, then both again by the forced runs of
    # 12-13 Nov 2026 at 9984588b, opengwasdb 0.9.1 (9c98a52), which lift the
    # eQTLGen Trait positions into GRCh38 (#460, opengwasdb#433): OGS-00001
    # rebuilt in 9 s and validating in 5 s, OGS-00002 re-completed in 82 s and
    # validating in 4.5 s, `build_elapsed_s` summing each run's steps. Both are
    # format 0.2.0 Stores. No step reported the format, so it is what `opengwasdb info`
    # read from each Store on 25 Nov 2026 (#512's backfill).
    # OGS-00001's counts match the earlier records it replaces, and OGS-00002's
    # are its re-completion's: imputation inside its 23 cis regions only.
    # OGS-00001 was then rebuilt and completed by one forced run on 25 Nov 2026 at
    # opengwasdb 69c2945 (0.17.0), the first Ragged self-completion and 0.3.0
    # release of this Store (#514): its record is the completion's, a 118,103
    # variant Reference-Completed Store (86,376 observed, 31,727 imputed, none
    # missing) whose `build_elapsed_s` (204.217) sums all five steps: build 7.136,
    # validate 3.855, complete 162.085, completion-validate 3.307 and the
    # Observed-View Check 27.834. Its counts differ from OGS-00002's last completion
    # only in indels, whose ALIDs spell the reference allele first (opengwasdb
    # ADR 0079).
    "OGS-00001": {
        "format_version": "0.3.0",
        "n_analyses": 10,
        "n_variants": 118103,
        "n_associations": 118100,
        "association_coverage": "cis",
        "reference_assembly": None,
        "store_bytes": 14663368,
        "has_hm3": False,
        "has_rho": None,
        "n_top_hits": None,
        "build_elapsed_s": 204.217,
        "validate_status": "passed",
        "completion_state": "reference_completed",
    },
    "OGS-00002": {
        "format_version": "0.2.0",
        "n_analyses": 10,
        "n_variants": 123895,
        "n_associations": 123892,
        "association_coverage": "cis",
        "reference_assembly": None,
        "store_bytes": 11715533,
        "has_hm3": False,
        "has_rho": None,
        "n_top_hits": None,
        "build_elapsed_s": 86.939,
        "validate_status": "passed",
        "completion_state": "reference_completed",
    },
    # Rebuilt by the owner-approved forced run of 17 Nov 2026 (#232, #197,
    # #344) at opengwasdb 0.10.0: `register` wrote this record, the build took
    # 855 s and validate 89 s (964.505 s across the run's steps), and the Store
    # it published holds 21,327,043 variants where the 0.1.0 Store it replaced
    # held 21,230,615. No step reported the format; it is the 0.2.2 that
    # `opengwasdb info` read from the Store (#512's backfill).
    # Rebuilt again by the owner-approved forced run of 25 Nov 2026 at opengwasdb
    # 69c2945 (0.17.0), the first Dense Store at format 0.3.0 and the first to carry
    # a Rho Matrix (#514): 10 Analyses and 21,327,043 variants as before, build 1007.9 s,
    # rho 84.7 s, indexed-subset-hm3 14.1 s, overview 1.2 s and validate 95.7 s
    # (1203.573 s across the steps), 2,822,806,708 bytes on disk.
    "OGS-00003": {
        "format_version": "0.3.0",
        "n_analyses": 10,
        "n_variants": 21327043,
        "n_associations": None,
        "association_coverage": "gwas",
        "reference_assembly": None,
        "store_bytes": 2822806708,
        "has_hm3": True,
        "has_rho": True,
        "n_top_hits": None,
        "build_elapsed_s": 1203.573,
        "validate_status": "passed",
        "completion_state": "observed_only",
    },
    # The last migrated record until the owner-approved forced run of 18 Nov
    # 2026 (#232, #197, #344) replaced it with `register`'s own output: 9
    # Analyses (the bundle excludes GCST003566), 23,726,262 variants, a build of
    # 2,669 s and a validate of 246 s (2,946.643 s across the run's steps), and
    # `passed` with no warnings where the migrated record carried
    # `passed_with_warnings`. `variant_reference: provided` and `rsid_conflicts`
    # are the documented conditional keys a Hybrid build records, and the Store
    # is format 0.2.2.
    "OGS-00004": {
        "format_version": "0.2.2",
        "n_analyses": 9,
        "n_variants": 23726262,
        "n_associations": None,
        "association_coverage": "gwas",
        "reference_assembly": None,
        "store_bytes": 4028265229,
        "has_hm3": True,
        "has_rho": None,
        "n_top_hits": None,
        "build_elapsed_s": 2946.643,
        "validate_status": "passed",
        "completion_state": "observed_only",
        "variant_reference": "provided",
        "rsid_conflicts": {"policy": "refuse", "n_keys": 0, "n_variants": 0},
    },
    # Rebuilt at opengwasdb 7b0c42d and re-registered by `register` on 8 Oct
    # 2026 (#195), then again by the owner-approved forced run of 18 Nov 2026
    # (#232, #197, #344): 10 Analyses, 18,483,436 variants where the replaced
    # Store held 14,763,864, a build of 1,844 s and a validate of 153 s
    # (2,029.08 s across the run's steps). Still `passed_with_warnings` on
    # GCST003898's EAF orientation, now with 99 overlapping variants where it
    # read 120. The build and validate records carry no format_version (it is
    # what `opengwasdb info` read, #512's backfill), association count or store size, and `register`
    # no longer invents any of them. `variant_reference: provided` and
    # `rsid_conflicts` are the documented conditional keys for a Hybrid build
    # over a recipe naming an existing panel, and the Store is format 0.2.2.
    "OGS-00005": {
        "format_version": "0.2.2",
        "n_analyses": 10,
        "n_variants": 18483436,
        "n_associations": None,
        "association_coverage": "gwas",
        "reference_assembly": None,
        "store_bytes": 3314973516,
        "has_hm3": True,
        "has_rho": None,
        "n_top_hits": None,
        "build_elapsed_s": 2029.08,
        "validate_status": "passed_with_warnings",
        "completion_state": "observed_only",
        "variant_reference": "provided",
        "rsid_conflicts": {"policy": "refuse", "n_keys": 0, "n_variants": 0},
    },
    # Rebuilt from the unchanged bundle at opengwasdb d405de0 and re-registered
    # on 22 Oct 2026 (#332): the format-0.1.0 Store published in September
    # failed `validate` for the missing variant-centric index, which only a
    # format-0.2.0 build writes (#344). Null is again what no step reported.
    # Rebuilt a second time from the same bundle on 23 Oct 2026, at 2f308cb,
    # which takes the declared Association Coverage as a build input
    # (opengwasdb#298, #341): the first rebuild had recorded the builder's own
    # `cis_and_signals` default, and the store now records the declared
    # `signals_only` and the assembly nothing reported.
    # Rebuilt and re-completed under its own id on 11 Nov 2026 by a forced run
    # at opengwasdb ea81c4a (0.9.0; #224, opengwasdb#430): `register` wrote the
    # record for the Reference-Completed Store it published, completed only
    # inside the regions its build recorded, so the counts are that Store's and
    # `build_elapsed_s` sums the run's steps (build 1,194 + top hits 10 +
    # validate 52 + complete 2,371 + validate 55 + Observed-View Check 290 s).
    # Rebuilt and re-completed again on 25 Nov 2026 (#524) by a forced run at
    # opengwasdb c8ebe4ca (0.20.0), at format 0.3.0, from the source bytes now on
    # disk (the registry's sizes and checksums for 198 re-materialised files were
    # updated first): `build_elapsed_s` sums build 1,434.88 + top hits 7.134 +
    # validate 74.647 + complete 3,406.504 + completion-validate 92.545 + the
    # Observed-View Check 325.673 s. Its Observed-Only build holds 55,288,391
    # associations in 11,491,840 variants (the 0.2.1 build: 58,054,212 and
    # 12,086,463): the engine drops 2,766,003 unharmonised indel rows
    # (`indel_ssf_unharmonised`) and 36 conflicting duplicates, and reads 218 rows
    # the 0.2.1 build had omitted from files that list one key twice. Completion
    # then imputes 2,159,513 cells (1,038,186 at 0.2.1: panel indels are placed
    # reference-first, opengwasdb ADR 0079) and leaves 923 missing.
    # Rebuilt from source at format 0.4.0 by #566's stage 1 (3 Dec 2026, opengwasdb
    # 0.33.0, 2ae3490e) in the new Artifact Root, Observed-Only: the same 1,400
    # Analyses, 11,491,840 variants and 55,288,391 associations as the 0.3.0
    # Observed-Only build. Reference-Completed there by #601 at opengwasdb 0.36.1
    # (9 Dec 2026, published 10 Dec) against the EUR composite panel (OGL-00007):
    # 17,608,129 variants, 73,551,582 associations, 2,280,413,349 bytes, and
    # Clumps with 3,700 loci at 5e-8. No Rho or Top Hits: its recipe plans neither.
    "OGS-00006": {
        "format_version": "0.4.0",
        "n_analyses": 1400,
        "n_variants": 17608129,
        "n_associations": 73551582,
        "association_coverage": "signals_only",
        "reference_assembly": None,
        "store_bytes": 2280413349,
        "has_hm3": False,
        "has_rho": None,
        "n_top_hits": None,
        "has_clumps": True,
        "n_loci_5e8": 3700,
        "n_unclumped_5e8": 6204,
        "build_elapsed_s": 19008.717,
        "validate_status": "passed_with_warnings",
        "completion_state": "reference_completed",
    },
    # Rebuilt by a forced run on 25 Nov 2026 at opengwasdb 69c2945 (0.17.0), the
    # first forced 0.3.0 release of any Store (#514): `register` wrote this
    # record. The counts fall from the 0.2.1 build's 171,006 variants and
    # 202,803 associations because the engine's indel rule (opengwasdb ADR 0079
    # section 7, `admission/14` `indel_ssf_unharmonised`, opengwasdb#381)
    # refuses 13,355 indel source rows, the only rows of 11,190 variants; the
    # 10 Analyses and the regions are unchanged.
    "OGS-00007": {
        "format_version": "0.3.0",
        "n_analyses": 10,
        "n_variants": 159816,
        "n_associations": 189448,
        "association_coverage": "cis_and_signals",
        "reference_assembly": None,
        "store_bytes": 17407695,
        "has_hm3": False,
        "has_rho": None,
        "n_top_hits": None,
        "build_elapsed_s": 11.419,
        "validate_status": "passed",
        "completion_state": "observed_only",
    },
}


class TestCommittedValidationRecords(unittest.TestCase):
    """Every committed record is the register shape, and says only what it recorded."""

    def load(self, store_id: str) -> dict:
        path = REPO_ROOT / "stores" / store_id / "validation.yaml"
        self.assertTrue(path.is_file(), f"{store_id} validation.yaml must exist")
        with path.open(encoding="utf-8") as fh:
            record = yaml.safe_load(fh)
        self.assertIsInstance(record, dict, f"{store_id} validation.yaml must be a mapping")
        return record

    def test_every_record_is_the_register_shape(self) -> None:
        """Each record carries the register-written validator, environment and observed keys.

        `observed` may also carry a conditional key `register` documents, with a
        documented value, and nothing else.
        """
        for store_id in STORES:
            record = self.load(store_id)

            for key in ("status", "validated_at", "validator", "build_environment", "observed", "checks"):
                self.assertIn(key, record, f"{store_id} is missing the register key {key!r}")

            environment = set(record["build_environment"])
            self.assertEqual(
                environment | POSTDATED_BUILD_ENVIRONMENT_FIELDS,
                set(BUILD_ENVIRONMENT_FIELDS),
                f"{store_id}.build_environment must carry exactly the register keys",
            )
            observed = record["observed"]
            # The postdating keys were not written by the `register` that wrote
            # these records; every other register key is present, with an absent
            # measurement recorded as null.
            self.assertEqual(
                set(OBSERVED_FIELDS) - set(observed) - POSTDATED_OBSERVED_FIELDS,
                set(),
                f"{store_id}.observed must carry every register key, with absent "
                "measurements recorded as null",
            )
            if COMPLETION_STATE_FIELD in observed:
                self.assertIn(
                    observed[COMPLETION_STATE_FIELD],
                    PUBLISHED_COMPLETION_STATES,
                    f"{store_id}.observed.{COMPLETION_STATE_FIELD} is not a "
                    "completion state a Store can be published in",
                )
            extra = set(observed) - set(OBSERVED_FIELDS)
            self.assertEqual(
                extra - set(CONDITIONAL_OBSERVED_VALUES) - set(CONDITIONAL_OBSERVED_MAPPINGS),
                set(),
                f"{store_id}.observed carries keys register does not document writing",
            )
            for key in sorted(extra & set(CONDITIONAL_OBSERVED_VALUES)):
                self.assertIn(
                    observed[key],
                    CONDITIONAL_OBSERVED_VALUES[key],
                    f"{store_id}.observed.{key} is {observed[key]!r}, not a documented value",
                )
            for key in sorted(extra & set(CONDITIONAL_OBSERVED_MAPPINGS)):
                self.assertEqual(
                    set(observed[key]),
                    set(CONDITIONAL_OBSERVED_MAPPINGS[key]),
                    f"{store_id}.observed.{key} carries {sorted(observed[key])}, not the "
                    f"{sorted(CONDITIONAL_OBSERVED_MAPPINGS[key])} a record holds",
                )
            self.assertEqual(
                record["validator"]["name"],
                VALIDATOR_NAME,
                f"{store_id} must name the register validator",
            )

    def test_no_record_names_a_deleted_adapter_as_validator(self) -> None:
        """No Validation Record points its provenance at an adapter ADR 0023 deleted."""
        for store_id in STORES:
            name = str(self.load(store_id)["validator"]["name"])
            for adapter in DELETED_ADAPTERS:
                self.assertNotIn(
                    adapter,
                    name,
                    f"{store_id} names the deleted adapter {adapter!r} as its validator",
                )

    def test_validator_version_is_the_recorded_opengwasdb_revision(self) -> None:
        """The validator version is the opengwasdb revision the record's build_environment names."""
        for store_id in STORES:
            record = self.load(store_id)
            environment = record["build_environment"]
            commit = environment.get("opengwasdb_commit")
            self.assertTrue(commit, f"{store_id} must record an opengwasdb commit")
            # A post step added in place (#531, #532) validates at a later engine
            # than the build, which the record keeps in `engines` beside the build's:
            # the validator is the engine whose `steps` include the final validate.
            engines = environment.get("engines") or []
            final = next(
                (name for name in ("completion-validate", "validate")
                 if any(name in (e.get("steps") or []) for e in engines)),
                None,
            )
            expected = (
                {e.get("opengwasdb_commit") for e in engines if final in (e.get("steps") or [])}
                if final else {commit}
            )
            self.assertEqual(
                {record["validator"]["version"]},
                {f"opengwasdb@{c}" for c in expected},
                f"{store_id}.validator.version must name the engine that ran its final validate",
            )

    def test_already_registered_records_keep_their_observed_measurements(self) -> None:
        """Every record registered through the workflow keeps its observed block, exactly pinned.

        OGS-00003 and OGS-00007 are pinned as #514's forced 0.3.0 rebuilds
        recorded them, OGS-00001 as #514's forced 0.3.0 self-completion recorded
        it, OGS-00002 as the #348 and #460 re-registrations recorded it, OGS-00004
        and OGS-00005 as the #232 forced rebuilds recorded them, and OGS-00006 as
        #566's fresh 0.4.0 Observed-Only build in the new Artifact Root recorded it.
        """
        self.assertEqual(set(GOLDEN_OBSERVED), set(REREGISTERED) | set(COMPLETED_040))
        for store_id, expected in GOLDEN_OBSERVED.items():
            self.assertEqual(
                self.load(store_id)["observed"],
                expected,
                f"{store_id}.observed changed; a registered record changes only "
                "through a Release Erratum, another registration or the #502 backfill",
            )

    def test_reregistered_records_name_the_release_they_replaced(self) -> None:
        """A forced re-registration records where the replaced release was archived (#195)."""
        for store_id in REREGISTERED:
            replaced = self.load(store_id).get("replaced") or {}
            archive = str(replaced.get("archive", ""))
            self.assertRegex(
                archive,
                rf"/{store_id}/replaced/[0-9]{{8}}T[0-9]{{6}}Z$",
                f"{store_id} must name the replaced/<UTC>/ archive of the release it replaced",
            )
            self.assertTrue(replaced.get("replaced_at"), f"{store_id} must record when it replaced it")

    def test_040_completions_replaced_their_own_observed_only_release(self) -> None:
        """A 0.4.0 completion replaced the Observed-Only release of its id in the new root (#601, ADR 0037).

        Its record names that release's archive under /data/opengwasdb/stores-0.4.0,
        not the previous root, and describes the completed Store.
        """
        self.assertFalse(set(COMPLETED_040) & set(REREGISTERED))
        for store_id in COMPLETED_040:
            record = self.load(store_id)
            archive = str((record.get("replaced") or {}).get("archive", ""))
            self.assertRegex(
                archive, rf"^/data/opengwasdb/stores-0\.4\.0/{store_id}/replaced/[0-9]{{8}}T[0-9]{{6}}Z$", store_id
            )
            self.assertEqual(record["observed"]["format_version"], "0.4.0", store_id)
            self.assertEqual(record["observed"]["completion_state"], "reference_completed", store_id)

    def test_recorded_format_versions_are_ones_opengwasdb_stamps(self) -> None:
        """Every committed record's format_version is MAJOR.MINOR.PATCH or null, never a two-part name."""
        recorded = sorted(path.parent.name for path in (REPO_ROOT / "stores").glob("OGS-*/validation.yaml"))
        self.assertTrue(set(STORES) <= set(recorded), "every pinned store must have a committed record")
        for store_id in recorded:
            # A record with no observed block records no version.
            version = (self.load(store_id).get("observed") or {}).get("format_version")
            if version is None:
                continue
            self.assertIsInstance(version, str, f"{store_id}.observed.format_version must be a string")
            self.assertIsNotNone(
                FORMAT_VERSION_SHAPE.fullmatch(version),
                f"{store_id}.observed.format_version {version!r} is not MAJOR.MINOR.PATCH; "
                "a two-component value names a retired pre-reset encoding, not this Store's",
            )

    def test_migrated_records_record_absence_rather_than_inventing(self) -> None:
        """The migrated records record every unrecorded measurement as null, never a value."""
        for store_id in MIGRATED:
            record = self.load(store_id)
            observed = record["observed"]
            for field in OBSERVED_FIELDS:
                if field == "validate_status" or field not in observed:
                    # `completion_state` postdates these records (#307).
                    continue
                self.assertIsNone(
                    observed[field],
                    f"{store_id}.observed.{field} must be null: the Validation Record never "
                    f"recorded it, so it is absent rather than invented (got {observed[field]!r})",
                )

    def test_migrated_records_preserve_their_recorded_evidence(self) -> None:
        """The container changes; the checks, reports, warnings and errors survive it."""
        for store_id in MIGRATED:
            record = self.load(store_id)
            self.assertIn("checks", record, store_id)
            self.assertIn("reports", record, store_id)
            self.assertIn("warnings", record, store_id)
            self.assertIn("errors", record, store_id)
            self.assertTrue(record["reports"].get("build_report"), f"{store_id} keeps its build report pointer")
            self.assertEqual(record["errors"], [], f"{store_id} recorded no blocking error")

    def test_validate_status_agrees_with_the_release_verdict(self) -> None:
        """The carried verdict matches the record's own status, the value the master list publishes."""
        for store_id in STORES:
            record = self.load(store_id)
            self.assertEqual(
                record["observed"]["validate_status"],
                record["status"],
                f"{store_id}.observed.validate_status must agree with the release-level status",
            )
            self.assertIn(
                record["status"],
                ("not_run", "passed", "failed", "passed_with_warnings"),
                f"{store_id}.status must be a documented verdict",
            )


class TestPublishedCompletionState(unittest.TestCase):
    """A record's `observed.completion_state` is the Store that was published (#307, ADR 0037).

    Under single-id completion a bundle declares `reference_completed` while
    its Observed-Only Store is what is published, so the declaration is not the
    published state. `register` records the phase it publishes: the build
    phase publishes the Observed-Only Store, the completion phase publishes the
    completed one, and a two-id child's only phase publishes its completed
    Store. The record says which; the master list reports it.
    """

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.td = Path(self.temp_dir.name)
        self.stores = self.td / "stores"
        self.artifacts = self.td / "artifacts"
        self.stores.mkdir()
        self.artifacts.mkdir()

    def make_bundle(
        self,
        store_id: str,
        *,
        completion_state: str = "observed_only",
        derived_from: str | None = None,
    ):
        """A minimal Release Bundle on disk, with both blocks when it completes its own Store."""
        store_dir = self.stores / store_id
        store_dir.mkdir(parents=True)
        release = {
            "store_id": store_id,
            "label": f"label-{store_id}",
            "status": "candidate",
            "derived_from": derived_from,
            "created_at": "2026-08-18T08:51:59Z",
            "description": "mock",
            "source_snapshot_id": "mock-snapshot",
            "generator": {"commands": ["generate.py"]},
        }
        build: dict = {
            "store_id": store_id,
            "layout": "dense",
            "completion_state": completion_state,
            "post": {"top_hits": False, "overview": True, "validate": True},
        }
        if completion_state == "reference_completed":
            build["complete"] = {
                "command": "complete-dense",
                "options": {"ancestry": "EUR"},
            }
            if derived_from is None:
                build["build"] = {
                    "command": "build-dense-vcf",
                    "options": {"source-assembly": "hg38"},
                }
        else:
            build["build"] = {
                "command": "build-dense-vcf",
                "options": {"source-assembly": "hg38"},
            }
        (store_dir / "release.yaml").write_text(yaml.safe_dump(release), encoding="utf-8")
        (store_dir / "build.yaml").write_text(yaml.safe_dump(build), encoding="utf-8")
        (store_dir / "analyses.tsv").write_text(
            "analysis_id\tsource_file\nana1\t/path/to/file1.vcf.gz\n", encoding="utf-8"
        )
        return bundle_module.load(store_id, registry_root=self.stores)

    def records_for(self, store_id: str, steps: list) -> dict:
        """The step records a register job reads: elapsed time, and validate's JSON verdict."""
        records: dict[str, dict] = {}
        for step in steps:
            stdout = ""
            if step.name in ("validate", "completion-validate"):
                stdout = json.dumps({"errors": [], "ok": True, "warnings": []}) + "\n"
            records[step.name] = {
                "step": step.name,
                "store_id": store_id,
                "exit_code": 0,
                "success": True,
                "elapsed_seconds": 1.0,
                "stdout": stdout,
                "stderr": "",
                "record_path": f"records/{step.name}.json",
            }
        return records

    def observed_for(self, store_id: str, phase: str, **bundle_kwargs) -> dict:
        b = self.make_bundle(store_id, **bundle_kwargs)
        steps = plan(b, artifact_root=self.artifacts)
        phase_steps = [s for s in steps if s.phase == phase]
        self.assertTrue(phase_steps, f"{store_id} must have a {phase} phase")
        return harvest_observed_measurements(
            phase_steps, self.records_for(store_id, phase_steps), b
        )

    def test_a_single_id_build_phase_records_the_observed_only_store(self) -> None:
        """The build phase publishes the Observed-Only Store, whatever the bundle declares."""
        observed = self.observed_for(
            "OGS-00081", BUILD_PHASE, completion_state="reference_completed"
        )
        self.assertEqual(observed[COMPLETION_STATE_FIELD], "observed_only")

    def test_a_single_id_completion_phase_records_the_completed_store(self) -> None:
        """The completion phase replaces it with the reference-completed Store."""
        observed = self.observed_for(
            "OGS-00082", COMPLETION_PHASE, completion_state="reference_completed"
        )
        self.assertEqual(observed[COMPLETION_STATE_FIELD], "reference_completed")

    def test_a_two_id_child_records_the_completed_store(self) -> None:
        """A two-id child's one phase publishes a completed Store (ADR 0007)."""
        parent = self.make_bundle("OGS-00083")
        self.assertIsNotNone(parent)
        observed = self.observed_for(
            "OGS-00084",
            BUILD_PHASE,
            completion_state="reference_completed",
            derived_from="OGS-00083",
        )
        self.assertEqual(observed[COMPLETION_STATE_FIELD], "reference_completed")

    def test_an_observed_only_release_records_the_store_it_publishes(self) -> None:
        observed = self.observed_for("OGS-00085", BUILD_PHASE)
        self.assertEqual(observed[COMPLETION_STATE_FIELD], "observed_only")
        self.assertIn(COMPLETION_STATE_FIELD, OBSERVED_FIELDS)


if __name__ == "__main__":
    unittest.main()
