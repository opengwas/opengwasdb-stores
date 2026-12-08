#!/usr/bin/env python3
"""A whole-stack crash of a forced release at each kind of boundary, through the entry point (#195).

At each boundary below, a forced `workflow/release.py` run is killed. The kill
is SIGKILL to its whole process group: the entry point, Snakemake and the
register job die together, as they would on a host crash, and no hook,
`finally` or settlement runs. The next run through the same supported entry
point must then recover:

- after the publication marker exists (every boundary from `marker-written` on,
  `marker-removed` included), the next run finishes the publication, clears
  Snakemake's mark that the killed register job's output is incomplete, and
  then has nothing left to do;
- before it (`snapshots-taken`, `publication-started`), nothing was published:
  the old Store and Validation Record stand, the leftover snapshot makes the
  next run refuse (the decision of 7 Oct 2026). Once an operator resolves it
  through the entry point (`--resolve-snapshot delete` before any job ran,
  `restore` after) and clears Snakemake's stale lock, a forced run replaces the
  release.

Every entry-point boundary is crashed here. The register job's boundaries are
crashed here by kind, because each costs a whole release: the register suite
(tests/register) already kills the publication transaction at every one of them
and completes it, in seconds. What this suite adds is Snakemake's view of the
killed job, and that differs between them only in whether the publication
marker exists and whether the job's output, `records/register.json`, has been
written. One boundary of each kind is crashed here.

One case more kills a release that completes its own Store (ADR 0037)
part-way through its completion phase's deletion of the Store it replaced
(`old-store-deleting`, #309), and the next run finishes it. That release is a
copy of the published one whose bundle gained a `complete` block (#305), so
its run is the completion phase alone.

Each boundary has its own directories, so Snakemake's metadata for one cannot
make another look up to date.

Run from the repository root:
    pixi run -e dev python3 tests/workflow/test_release_faults.py
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT: Path = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_workflow  # noqa: E402
from ogstores import paths, register, release, run  # noqa: E402
from test_workflow import (  # noqa: E402
    SNAKEFILE_PATH,
    create_dense_fixture_store,
    find_snakemake_cmd,
    release_argv,
    run_release,
)

STORE_ID = "OGS-00099"

# One register-job boundary of each kind Snakemake can see; the register suite
# crashes the transaction at all of them.
REGISTER_JOB_KINDS: dict[str, str] = {
    "publication-started": "no marker yet",
    "store-published": "marker, register.json not yet written",
    "register-record-written": "marker and register.json",
}

# The boundaries crashed here, in the order a forced release crosses them:
# every entry-point boundary, and the register job's by kind.
BOUNDARIES: tuple[str, ...] = (
    "snapshots-taken",
    "publication-started",
    "store-published",
    "register-record-written",
    "before-settle",
    "metadata-cleaned",
    "marker-removed",
)
BEFORE_PUBLICATION: frozenset[str] = frozenset({"snapshots-taken", "publication-started"})


def records_of(records_dir: Path) -> dict[str, tuple[int, bytes]]:
    return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in sorted(records_dir.iterdir())}


_TEMPLATE_DIR: tempfile.TemporaryDirectory | None = None


# The Increment route's refusal and interruption coverage (#560) sits in the named selectors
# above, reusing its committed fixtures: a subclass runs only the cases named for it, and
# the rest of its parent's tests stay in tests/increments.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "increments"))
import test_increment_execution as _increment_execution  # noqa: E402
import test_increment_publication as _increment_publication  # noqa: E402
import test_publish_increment_entrypoint as _increment_entrypoint  # noqa: E402


def _only(parent: type[unittest.TestCase], *names: str) -> dict[str, None]:
    missing = set(names) - set(dir(parent))
    assert not missing, f"{parent.__name__} has no {sorted(missing)}"
    return {name: None for name in dir(parent) if name.startswith("test_") and name not in names}


class TestEveryBoundaryThroughTheEntryPointOfAnIncrementPublication(_increment_publication.TestIncrementPublication):
    """Each durable publication boundary and each refusal before the marker, on the Increment route."""

    locals().update(_only(
        _increment_publication.TestIncrementPublication,
        "test_all_durable_post_marker_boundaries_recover",
        "test_publication_syncs_parent_entries_before_marker_and_archive_moves",
        "test_crash_after_first_prepare_rename_reuses_only_verified_orphan",
        "test_changed_orphan_leaves_canonical_release_untouched",
        "test_unrecognised_empty_directory_in_orphan_is_preserved",
        "test_crash_before_marker_retries_verified_prepared_payload",
        "test_corruption_of_live_bundle_refuses_before_restarting_store_swap",
        "test_corruption_of_live_work_leaves_post_exchange_marker_pending",
        "test_no_exchange_support_leaves_no_marker_or_live_changes",
        "test_unchanged_bytes_on_a_newer_parent_register_refuse",
        "test_changed_cpra_consumed_bytes_refuse_publication",
        "test_a_splice_record_beyond_the_checked_fields_must_match_the_plan",
        "test_every_planned_step_record_must_match_the_plan",
        "test_a_malformed_step_record_argv_is_a_controlled_refusal",
        "test_a_canonical_increment_parent_cannot_be_replaced_by_its_partial_alias",
        "test_a_replaced_observed_view_verdict_with_intact_metadata_is_refused",
        "test_prepared_payload_binds_every_step_record_digest",
        "test_a_drop_with_only_excluded_candidates_publishes_from_its_splice_alone",
    ))


class TestEveryBoundaryThroughTheEntryPointOfAnIncrementRecovery(_increment_entrypoint.TestPublishIncrementRecovery):
    """The public task replays a prepared or published Increment from its durable marker."""

    locals().update(_only(
        _increment_entrypoint.TestPublishIncrementRecovery,
        "test_prepared_payload_refuses_changed_splice_record_bytes",
        "test_default_retry_cleans_private_stores_after_marker_removal",
    ))



class TestLiveAndInterruptedRunsOfAnIncrementPublication(_increment_publication.TestIncrementPublication):
    """The ordinary release lock and the private Increment lease against concurrent runs."""

    locals().update(_only(
        _increment_publication.TestIncrementPublication,
        "test_publication_uses_the_ordinary_release_lock",
        "test_ordinary_staged_force_respects_the_private_increment_lock",
        "test_ordinary_staged_release_replays_bundle_exchange_before_checking_amendments",
    ))


if __name__ == "__main__":
    unittest.main()
