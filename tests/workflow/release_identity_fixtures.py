"""The release-identity fixtures the workflow suite's #627 Snakefile case needs.

A copy of the minimum of `tests/release-identity/test_release_identity.py`'s
synthetic registry, fake Store and fake engine, kept beside the case that
runs the real Snakefile. The workflow suite imports it as a sibling module, as
`tests/release-versioning` imports `script_modules` (the test runner puts a
suite's directory first on `sys.path`), so nothing is loaded by file path.
Keep it in step with that suite's helpers of the same names.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

from ogstores import bundle, paths, release_identity, run
from ogstores import store_info as store_info_module
from ogstores.plan import OBSERVED_VIEW_CHECK_STEP, plan

STORE_ID = "OGS-00042"
CURRENT = "a9e8bc825af692cdb5bb7cba39d56d11654fcebe"
SYNTHETIC_DIGEST = "opengwasdb-store-content-sha256-v1"
CATALOG_COLUMNS = (
    "analysis_id", "stored_effect_scale", "sample_size_kind", "sample_size_scope", "sample_size",
    "original_effect_scale", "original_sd_method", "assigned_ancestry", "ancestry_assignment_method",
    "checksum", "checksum_algorithm", "source_file",
)


# -- a synthetic engine ------------------------------------------------------------------



class Engine:
    """What the stub engine offers: the locked one, with the content digest, or an older one without it."""

    content_digest = True


def info_stub(argv: Any) -> subprocess.CompletedProcess[str]:
    """`opengwasdb info <store> --format json [--fingerprint] [--content-digest]` for a fake Store."""
    store = Path(argv[2])
    if "--content-digest" in argv and not Engine.content_digest:
        return subprocess.CompletedProcess(argv, 2, "", "No such option: --content-digest")
    try:
        payload = json.loads((store / "info.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return subprocess.CompletedProcess(argv, 2, "", f"{store}: not a Store")
    data = (store / "data.bin").read_bytes()
    if "--fingerprint" in argv:  # sizes and metadata, never plane bytes
        payload["fingerprint"] = {"algorithm": "fixture-v1", "sha256": hashlib.sha256(
            f"{len(data)}:{json.dumps(payload, sort_keys=True)}".encode()).hexdigest()}
    if "--content-digest" in argv:
        payload["content_digest"] = {"algorithm": SYNTHETIC_DIGEST, "sha256": hashlib.sha256(data).hexdigest()}
    return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")


def fake_store(path: Path, release_id: str, content: str, *, store_id: str = STORE_ID,
               dense: str | None = None, **info: Any) -> Path:
    """A fake Store whose `info` reports `release_id`; `dense` adds a Hybrid's Dense Component."""
    path.mkdir(parents=True, exist_ok=True)
    (path / "info.json").write_text(
        json.dumps({"store_id": store_id, "release_id": release_id, **info}), encoding="utf-8")
    (path / "data.bin").write_text(content, encoding="utf-8")
    if dense is not None:
        fake_store(path / "dense", dense, content, store_id=f"{store_id}-dense")
    return path


# -- a synthetic registry ----------------------------------------------------------------


def write_bundle(root: Path, *, completes: bool, revision: Any = None, store_id: str = STORE_ID,
                 layout: str = "dense", build_options: dict[str, Any] | None = None,
                 complete_options: dict[str, Any] | None = None, post: dict[str, Any] | None = None,
                 derived_from: str | None = None) -> bundle.Bundle:
    """A registry bundle, Observed-Only or completing its own Store, that the Analysis Catalog also reads.

    With `derived_from` it is a two-id child instead: it completes that parent's Store, and builds nothing.
    """
    stores, artifacts = root / "stores", root / "artifacts"
    (stores / store_id).mkdir(parents=True, exist_ok=True)
    (artifacts / store_id / "records").mkdir(parents=True, exist_ok=True)
    release = {
        "store_id": store_id, "label": "identity", "status": "validated", "access_posture": "public",
        "source_collection_id": "c", "association_coverage": "gwas", "derived_from": derived_from,
        "created_at": "2026-12-17T00:00:00Z", "description": "fixture", "source_snapshot_id": "s",
        "release_kind": "pilot", "generator": {"commands": ["fixtures/generate.py"]},
    }
    hybrid = layout == "hybrid"
    build: dict[str, Any] = {
        "store_id": store_id, "layout": layout,
        "completion_state": "reference_completed" if completes else "observed_only",
        "post": {"top_hits": False, "rho": False, "overview": True, "validate": True, **(post or {})},
        "build": {
            "command": "build-hybrid" if hybrid else "build-dense-vcf",
            "options": build_options or {"source-assembly": "hg38"},
        },
    }
    if completes:
        build["complete"] = {
            "command": "complete-hybrid" if hybrid else "complete-dense",
            "options": complete_options or {"ld-panel": "/data/ld", "ancestry": "EUR"},
        }
    if derived_from is not None:
        del build["build"]
    if revision is not None:
        build[release_identity.REVISION_KEY] = revision
    (stores / store_id / "release.yaml").write_text(yaml.safe_dump(release), encoding="utf-8")
    (stores / store_id / "build.yaml").write_text(yaml.safe_dump(build), encoding="utf-8")
    row = ["a1", "sd", "total", "analysis_level", "1000", "sd", "declared_standardised", "EUR", "af_assigned",
           "a" * 64, "sha256", "/x/a1.vcf.gz"]
    (stores / store_id / "analyses.tsv").write_text(
        "\t".join(CATALOG_COLUMNS) + "\n" + "\t".join(row) + "\n", encoding="utf-8")
    return bundle.load(store_id, registry_root=stores)



def write_records(b: bundle.Bundle, artifacts: Path, phase: str, *, producer: str = CURRENT,
                  validator: str | None = None, argv_extra: tuple[str, ...] = ()) -> None:
    """A successful record for each of `phase`'s planned steps, as staging ran them."""
    partial = paths.partial_store_path(b.store_id, root=artifacts)
    store_token = str(paths.store_path(b.store_id, root=artifacts))
    for step in plan(b, artifact_root=artifacts):
        if step.phase != phase:
            continue
        argv = [
            token if index == step.published_store_arg or token != store_token else str(partial)
            for index, token in enumerate(step.argv)
        ]
        stdout = ""
        producing = step.name in ("build", "complete")
        if producing:
            argv += list(argv_extra)
            stdout = json.dumps({"n_variants": 10, "n_analyses": 1, "format_version": "0.3.0"}) + "\n"
        elif step.name in ("validate", "completion-validate"):
            stdout = json.dumps({"errors": [], "ok": True, "warnings": []}) + "\n"
        elif step.name == OBSERVED_VIEW_CHECK_STEP:
            stdout = json.dumps({"seed": 20261021, "totals": {}, "failures": [], "passed": True}) + "\n"
        record: dict[str, Any] = {
            "step": step.name, "store_id": b.store_id, "exit_code": 0, "success": True,
            "start_time": "2026-12-17T00:00:00Z", "end_time": "2026-12-17T00:00:05Z", "elapsed_seconds": 5.0,
            "argv": argv, "planned_argv": list(step.argv),
            "inputs": [str(p) for p in step.inputs], "outputs": [str(p) for p in step.outputs],
            "opengwasdb_rev": producer if producing else (validator or producer),
            "opengwasdb_version": "0.35.0", "opengwasdb_executable": "/fake/bin/opengwasdb",
            "stdout": stdout, "stderr": "",
            "record_path": str(paths.record_path(b.store_id, step.name, root=artifacts)),
        }
        run.write_record_atomically(record, paths.record_path(b.store_id, step.name, root=artifacts))


def write_register(artifacts: Path, step: str, inputs: list[Path], *, success: bool = True) -> None:
    """A register record that verified `inputs`, or that failed while listing them."""
    run.write_record_atomically(
        {"step": step, "success": success, "exit_code": 0 if success else 1, "inputs": [str(p) for p in inputs]},
        paths.record_path(STORE_ID, step, root=artifacts))


def registered(b: bundle.Bundle, status: str = "passed", **blocks: Any) -> bytes:
    """Write `b`'s Validation Record as registry history, and return its bytes."""
    text = yaml.safe_dump({"status": status, **blocks})
    (b.root / "validation.yaml").write_text(text, encoding="utf-8")
    return text.encode()



class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.td = Path(self._tmp.name)
        self.artifacts = self.td / "artifacts"
        for patcher in (patch.object(store_info_module, "_default_runner", info_stub),
                        patch.object(Engine, "content_digest", True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def reload(self, b: bundle.Bundle) -> bundle.Bundle:
        return bundle.load(b.store_id, registry_root=self.td / "stores")

    def register(self, b: bundle.Bundle, **kwargs: Any) -> dict[str, Any]:
        return register.register_release(
            self.reload(b), registry_root=self.td / "stores", artifact_root=self.artifacts, **kwargs
        )

    def partial(self) -> Path:
        return paths.partial_store_path(STORE_ID, root=self.artifacts)

    def live(self) -> Path:
        return paths.store_path(STORE_ID, root=self.artifacts)

    def marker(self) -> Path:

        return paths.publication_marker(STORE_ID, root=self.artifacts)

    def assert_nothing_published(self, b: bundle.Bundle, record: bytes | None, live: str | None = None) -> None:
        validation = b.root / "validation.yaml"
        self.assertEqual(validation.read_bytes() if validation.exists() else None, record)
        self.assertEqual((self.live() / "data.bin").read_text() if self.live().exists() else None, live)


CONTRACT_ALGORITHM = "opengwasdb-store-content-sha256-v1"
#: Engines that are not reviewed producers of the rule: #587's first merge, the pin before
#: #627 (both predate the rule or the digest), #579's merge carrying the rule without the
#: digest, and a commit a future lock could name.
UNREVIEWED = {
    "45ea0397": "45ea0397bbd368a30028227814b4e93f19693c8b",
    "6d105a51": "6d105a515c9cbd59cc9a167eb2f8af02df205dbd",
    "2c068160": "2c068160ee57aa6d4e0541b4c210b498202124e1",
    "a future lock": "e" * 40,
}

FAKE_ENGINE = """\
import hashlib, json, os, sys
from pathlib import Path

command, args = (sys.argv[1] if len(sys.argv) > 1 else "--help"), sys.argv[2:]
if command in ("--help", "-h") or "--help" in args:
    print("Commands: info complete-hybrid complete-hybrid-resume build-dense-rho clump regenerate-overview validate "
          "check-observed-view")
    sys.exit(0)
def append(path, text):
    with open(Path(path) / "data.bin", "a", encoding="utf-8") as handle:
        handle.write(text)
if command == "info":  # as `info_stub` answers
    store = Path(args[0])
    try:
        payload = json.loads((store / "info.json").read_text())
        data = (store / "data.bin").read_bytes()
    except FileNotFoundError:
        sys.exit(f"error: {store}: not a Store")
    if "--fingerprint" in args:
        payload["fingerprint"] = {"algorithm": "fixture-v1", "sha256": hashlib.sha256(
            f"{len(data)}:{json.dumps(payload, sort_keys=True)}".encode()).hexdigest()}
    if "--content-digest" in args:
        payload["content_digest"] = {"algorithm": "%s", "sha256": hashlib.sha256(data).hexdigest()}
    print(json.dumps(payload))
elif command in ("complete-hybrid", "complete-hybrid-resume"):
    # As a 0.4.0 writer: a checkpoint beside the destination, which a fresh start refuses
    # and `complete-hybrid-resume` takes every parameter from; removed once it is done.
    if command == "complete-hybrid":
        parent, dest = Path(args[0]), Path(args[1])
        release = args[args.index("--release-id") + 1]
        checkpoint = dest.parent / f".{dest.name}.checkpoint"
        if dest.exists() and "--overwrite" not in args:  # as the engine's `require_fresh_destination`
            sys.exit(f"error: Destination already exists: {dest}. Use overwrite=True.")
        if checkpoint.exists() and "--overwrite" not in args:
            sys.exit(f"error: {checkpoint} exists; resume it with complete-hybrid-resume {checkpoint}")
        checkpoint.mkdir(parents=True, exist_ok=True)
        (checkpoint / "build_params.json").write_text(json.dumps(
            {"source": str(parent), "dest": str(dest), "release": release}))
        # As the engine attests the panel it read, and keeps each finished block, in the checkpoint.
        (checkpoint / "panel-read-version").write_text("1")
        (checkpoint / "blocks").mkdir()
        (checkpoint / "blocks" / "0.done").write_text("block 0")
    else:
        checkpoint = Path(args[0])
        params = json.loads((checkpoint / "build_params.json").read_text())
        parent, dest, release = Path(params["source"]), Path(params["dest"]), params["release"]
        if dest.exists():  # as the engine's staging guard
            sys.exit(f"error: Destination already exists: {dest}. Use overwrite=True.")
        if not (checkpoint / "panel-read-version").is_file():  # as the engine's checkpoint check
            sys.exit(f"error: {checkpoint} has no panel attestation; it cannot be resumed")
    if os.environ.get("FAKE_INTERRUPT") == command:  # the work is staged beside, not at, its destination
        staging = dest.parent / f".{dest.name}.staging"
        staging.mkdir(parents=True, exist_ok=True)
        (staging / "data.bin").write_text("half")
        sys.exit("fake engine: interrupted")
    source = json.loads((parent / "info.json").read_text())
    built = (parent / "data.bin").read_text()
    if os.environ.get("FAKE_REPLACE_PANEL") == command:  # the panel is replaced after the start read it
        panel = Path(args[args.index("--ld-panel") + 1])
        (panel / "EUR" / "1" / "block.bin").write_bytes(b"panel-v2")
        built += "|panel-v2"
    for where, store_id in ((dest, source["store_id"]), (dest / "dense", source["store_id"] + "-dense")):
        where.mkdir(parents=True, exist_ok=True)
        (where / "info.json").write_text(json.dumps({
            "store_id": store_id, "release_id": release,
            "provenance": {"source_release_id": source["release_id"]}}))
        (where / "data.bin").write_text(built + "|completed")
    if os.environ.get("FAKE_TOUCH_INPUT"):
        (parent / "data.bin").write_text(built.upper())
    # Stopped after the destination is committed, as the engine commits it before removing its checkpoint.
    if os.environ.get("FAKE_STOP_BEFORE_CLEANUP") == command:
        sys.exit("fake engine: stopped before its checkpoint was removed")
    if os.environ.get("FAKE_STOP_MID_CLEANUP") == command:
        (checkpoint / "build_params.json").unlink()
        sys.exit("fake engine: stopped while its checkpoint was being removed")
    # Stopped while its recursive removal had reached the attestation, not yet the parameters or blocks.
    if os.environ.get("FAKE_STOP_PARTWAY_CLEANUP") == command:
        (checkpoint / "panel-read-version").unlink()
        sys.exit("fake engine: stopped partway through removing its checkpoint")
    import shutil
    shutil.rmtree(checkpoint)
    print(json.dumps({"n_variants": 10, "n_analyses": 1, "format_version": "0.4.0"}))
elif command == "clump":
    ld_store = Path(args[args.index("--ld-store") + 1].split("=", 1)[1])
    if os.environ.get("FAKE_TOUCH_INPUT"):
        (ld_store / "ld.bin").write_text("LD")
    if os.environ.get("FAKE_INTERRUPT") == command:  # killed part-way through writing the Store in place
        append(args[0], "|clu")
        sys.exit("fake engine: interrupted")
    append(args[0], "|clump")
elif command == "build-dense-rho":  # writes the Store in place, as Rho does
    append(args[0], "|rho")
elif command == "regenerate-overview":
    append(args[0], "|overview")
elif command == "validate":
    print(json.dumps({"errors": [], "ok": True, "warnings": []}))
elif command == "check-observed-view":
    verdict = json.dumps({"seed": 20261021, "totals": {}, "failures": [], "passed": True})
    output = Path(args[args.index("--output") + 1])
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(verdict)
    print(verdict)
else:
    sys.exit(f"fake engine: no command {command}")
sys.exit(1 if os.environ.get("FAKE_FAIL") == command else 0)
""" % CONTRACT_ALGORITHM



def tree_digest(files: dict[str, bytes]) -> dict[str, str]:
    """A non-Store input directory's digest as `release_identity.content_digest` documents its framing."""
    members = sorted([name, hashlib.sha256(data).hexdigest()] for name, data in files.items())
    return {"algorithm": "ogstores-content-sha256-v1",
            "sha256": hashlib.sha256(json.dumps(members).encode()).hexdigest()}


def write_tree(root: Path, files: dict[str, bytes]) -> Path:
    for name, data in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(data)
    return root


#: The fixture LD panel (`--ld-panel`, a root of `<ancestry>/<chr>/...`) and LD Store.
PANEL = {"EUR/1/block.bin": b"panel-v1"}
LD_STORE = {"ld.bin": b"ld"}
