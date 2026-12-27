"""Read manifest-level facts of a published Store through the engine's command line.

`opengwasdb info --format json` is the one sanctioned way the registry looks at
a Store (ADR 0023). This module holds its reader, with no opengwasdb import, so
`readiness` and `register` share it: importing `ogstores.register` must not load
the engine (`tests/bundle`, `TestImportCost`).
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

#: Runs an argv and returns its completed process; tests pass a stub.
Runner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


#: The flag that asks `info` for a digest of every byte of the Store (#627): the
#: opt-in `opengwasdb-store-content-sha256-v1` paired with it in the engine (#579,
#: released in v0.40.0). An engine without it refuses the flag, so a caller fails closed.
CONTENT_DIGEST_FLAG: str = "--content-digest"

#: The flag that asks `info` for each Analysis's `analysis_id` and `analysis_index`, in
#: physical order (`analysis_map`, opengwasdb v0.40.0, #596). The engine refuses a table
#: whose indices are not exactly 0..n-1, whose ids are blank or repeated, or whose row count
#: disagrees with the count the manifest records apart from it (#626).
ANALYSIS_MAP_FLAG: str = "--analysis-map"


def store_info(
    store_path: Path | str,
    runner: Runner | None = None,
    *,
    fingerprint: bool = False,
    content_digest: bool = False,
    analysis_map: bool = False,
) -> dict[str, Any]:
    """Read manifest-level facts through ``opengwasdb info --format json``.

    This is the one sanctioned way the registry looks at a published Store
    (ADR 0023): the core command owns opening the Store, and this function
    only parses its JSON. It reads no Store file or directory itself.
    `fingerprint` adds the release's content fingerprint (ADR 0112 §9: file
    sizes and metadata, not plane bytes); `content_digest` asks for a digest
    of every byte (`CONTENT_DIGEST_FLAG`); `analysis_map` the physical
    Analysis map (`ANALYSIS_MAP_FLAG`). All three come from one command, so
    with the digest they describe one guarded observation of the release.
    """
    argv = ["opengwasdb", "info", str(store_path), "--format", "json"]
    if fingerprint:
        argv.append("--fingerprint")
    if content_digest:
        argv.append(CONTENT_DIGEST_FLAG)
    if analysis_map:
        argv.append(ANALYSIS_MAP_FLAG)
    return run_engine_json(argv, runner=runner)


def run_engine_json(
    argv: Sequence[str],
    runner: Runner | None = None,
) -> dict[str, Any]:
    """Run an engine command that prints one JSON object, and return that object.

    The one runner behind every engine command line this repository reads
    (ADR 0023): ``store_info`` here, and ``ld_registry.provenance.ld_info``.
    A non-zero exit, output that is not JSON, or JSON that is not an object
    is a ValueError naming the command. ``runner`` replaces the subprocess in
    tests.
    """
    argv = list(argv)
    result = run_engine(argv, runner=runner)
    if result.returncode != 0:
        raise ValueError(
            f"`{' '.join(argv)}` failed: {result.stderr.strip() or result.stdout.strip()}"
        )
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError(f"`{' '.join(argv)}` did not print JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"`{' '.join(argv)}` printed {type(payload).__name__}, not an object")
    return payload


def run_engine(
    argv: Sequence[str],
    runner: Runner | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run an engine command line and return its completed process, output captured as text.

    The one runner behind every engine command line this repository runs to
    read its answer (ADR 0023): ``run_engine_json`` parses its JSON, and the
    LD recipe reads its exit and error (``ld_registry.recipe.require_plan_only``).
    Nothing here judges the exit; ``runner`` replaces the subprocess in tests.
    """
    return (runner or _default_runner)(list(argv))


@contextlib.contextmanager
def stream_engine(argv: Sequence[str], runner: Runner | None = None) -> Iterator[Any]:
    """Run an engine command line and yield its standard output as a text stream, read as it is written.

    For an answer too large to hold as one string: one Analysis of OGS-00011's HM3 subset is 443 MB
    of JSON. A non-zero exit is a ValueError naming the command, raised once the stream is read; an
    exception while reading stops the command. ``runner`` replaces the subprocess in tests, and its
    captured output is streamed from memory.
    """
    argv = list(argv)
    if runner is None:
        with _default_stream(argv) as stream:
            yield stream
        return
    result = runner(argv)
    if result.returncode != 0:
        raise ValueError(f"`{' '.join(argv)}` failed: {(result.stderr or result.stdout).strip()[-500:]}")
    yield io.StringIO(result.stdout)


@contextlib.contextmanager
def _default_stream(argv: list[str]) -> Iterator[Any]:
    with tempfile.TemporaryFile() as errors, \
            subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=errors, text=True) as process:
        try:
            yield process.stdout
            process.stdout.read()
        except BaseException:
            process.kill()
            raise
        if process.wait() != 0:
            errors.seek(0)
            said = errors.read().decode("utf-8", "replace").strip()[-500:]
            raise ValueError(f"`{' '.join(argv)}` failed: {said}")


def _default_runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), capture_output=True, text=True, check=False)


__all__ = ["ANALYSIS_MAP_FLAG", "CONTENT_DIGEST_FLAG", "Runner", "run_engine", "run_engine_json", "store_info",
           "stream_engine"]
