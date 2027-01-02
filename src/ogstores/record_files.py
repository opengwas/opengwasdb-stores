"""A record's large text files, plain or zipped (ADR 0048).

A Release Bundle's tables, a frozen Source Inventory and a Source Connector's
tables are text files in git. GitHub refuses a file over 100 MB, so a
table (or an inventory's ``.meta.yaml``) over `ZIP_ABOVE_BYTES` is stored gzipped,
as ``<name>.gz``, and every other file as plain text. This module is the one place that knows it:

- a record *names* the plain file (``analyses.tsv``), whichever form is stored;
- a sha256 or size is always of the unzipped text, so zipping changes no record;
- a file is held in one form. Both at once is refused: neither is known to be right.

Every function takes the plain name. It also takes the stored one, so a path
from `stored` can be passed on. A path that is itself named ``.gz`` by its
owner (a source file, say) is not a record file and has no business here.
"""

from __future__ import annotations

import contextlib
import fcntl
import gzip
import hashlib
import io
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import IO, TextIO, TypeVar

Read = TypeVar("Read")

#: Above this many bytes of text a record file is stored gzipped. GitHub warns at 50 MB and refuses 100 MB.
ZIP_ABOVE_BYTES: int = 50_000_000
ZIPPED_SUFFIX: str = ".gz"
#: The files that grow with the number of Analyses. Any other, such as `build.yaml`, is always plain.
ZIPPABLE: tuple[str, ...] = (".tsv", ".meta.yaml")
_BLOCK: int = 1 << 20


class RecordFileError(ValueError):
    """A record file is held both plain and zipped."""


def plain(path: Path | str) -> Path:
    """The name a record gives the file: `path` without the zipped suffix."""
    path = Path(path)
    return path.with_name(path.name.removesuffix(ZIPPED_SUFFIX))


def zipped(path: Path | str) -> Path:
    path = plain(path)
    return path.with_name(path.name + ZIPPED_SUFFIX)


def stored(path: Path | str) -> Path:
    """The file on disk: the zipped one when that is what is held, otherwise the plain name.

    The plain name is returned when neither exists, so a caller's own
    ``is_file()`` and its message about a missing file stay as they are.
    """
    text, packed = plain(path), zipped(path)
    if not os.path.lexists(packed):
        return text
    if os.path.lexists(text):
        raise RecordFileError(
            f"{text} is held both plain and zipped ({packed.name}), as a write that was stopped leaves it: "
            "write it again, or keep the right one"
        )
    return packed


def open_bytes(path: Path | str) -> IO[bytes]:
    """The file's text as bytes, unzipped."""
    path = stored(path)
    return gzip.open(path, "rb") if path.name.endswith(ZIPPED_SUFFIX) else path.open("rb")  # type: ignore[return-value]


def open_text(path: Path | str) -> TextIO:
    """The file opened as UTF-8 for `csv`: no newline is translated."""
    return io.TextIOWrapper(open_bytes(path), encoding="utf-8", newline="")


def read_bytes(path: Path | str) -> bytes:
    with open_bytes(path) as handle:
        return handle.read()


def read_text(path: Path | str) -> str:
    """The file's text with universal newlines, as `Path.read_text` gives it."""
    with io.TextIOWrapper(open_bytes(path), encoding="utf-8") as handle:
        return handle.read()


def digest(path: Path | str) -> tuple[str, int]:
    """The sha256 and the size in bytes of the unzipped text, in one read."""
    found, size = hashlib.sha256(), 0
    with open_bytes(path) as handle:
        while block := handle.read(_BLOCK):
            found.update(block)
            size += len(block)
    return found.hexdigest(), size


def sha256(path: Path | str) -> str:
    return digest(path)[0]


def read_with(reader: Callable[[Path], Read], path: Path | str) -> Read:
    """`reader(path)`, for a reader that opens the path itself, such as OpenGWASDB's `read_analyses`.

    It is given a zipped file's text in a temporary file, so the file is still
    parsed by its own reader.
    """
    path = stored(path)
    if not path.name.endswith(ZIPPED_SUFFIX):
        return reader(path)
    with tempfile.TemporaryDirectory(prefix="record-file-") as scratch:
        text = Path(scratch) / plain(path).name
        with open_bytes(path) as packed, text.open("wb") as handle:
            shutil.copyfileobj(packed, handle, _BLOCK)
        return reader(text)


def read_text_at(checkout: Path | str, revision: str, relative: Path | str) -> str:
    """The text a git `revision` holds for the record file `relative`, in whichever form it had then."""
    def show(path: Path) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            ["git", "-C", str(checkout), "show", f"{revision}:{path.as_posix()}"], capture_output=True, check=False)

    text, packed = show(plain(relative)), show(zipped(relative))
    if text.returncode == 0 and packed.returncode == 0:
        raise RecordFileError(f"{plain(relative)} is held both plain and zipped at {revision}")
    if text.returncode == 0:
        return text.stdout.decode("utf-8")
    if packed.returncode == 0:
        return gzip.decompress(packed.stdout).decode("utf-8")
    raise FileNotFoundError(text.stderr.decode(errors="replace").strip() or "git show failed")


@contextlib.contextmanager
def exclusive(path: Path | str, *, purpose: str = "lock", wait: bool = True) -> Iterator[None]:
    """Hold the record file's name, whichever form `path` gives, against others with the same `purpose`.

    With ``wait=False``, `BlockingIOError` when another holds it. The lock is
    on a hidden file beside the record, which NFS can lock too (a folder it
    can't), and which goes with the lock. One opened before its holder removed
    it locks nothing, so that is checked and tried again.
    """
    name = plain(path)
    name = name.with_name(f".{name.name}.{purpose}")
    while True:
        with name.open("a") as held:
            try:
                fcntl.flock(held, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError:  # another's file now
                raise
            except OSError:  # no locks here, so nobody holds it
                name.unlink(missing_ok=True)
                raise
            try:
                current = os.path.samestat(os.fstat(held.fileno()), name.stat())
            except FileNotFoundError:
                current = False
            if not current:
                continue
            try:
                yield
            finally:
                name.unlink(missing_ok=True)
            return


def write_text(path: Path | str, text: str) -> Path:
    """Write `text` in the form its size asks for, atomically and durably; return the file written.

    The other form, left by an earlier write, is removed once the new one is
    in place. Stopped between the two, both remain: a reader refuses them
    rather than guess, and writing again leaves one. The text is never lost.
    A file that is read while it is written must not change form, so a table
    that others read is replaced with its whole directory (`emit`, an
    Increment's publication), not in place. The same text always gives the same bytes.
    """
    data = text.encode("utf-8")
    target, other = plain(path), zipped(path)
    if len(data) > ZIP_ABOVE_BYTES and target.name.endswith(ZIPPABLE):
        target, other = other, target
        data = _gzip(data)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    try:
        with temporary.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        # Two writers of different sizes must not each remove the other's file: no lock, no write.
        with exclusive(path):
            os.replace(temporary, target)
            other.unlink(missing_ok=True)
        folder = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return target


def main(argv: list[str] | None = None) -> int:
    """`python -m ogstores.record_files FILE...`: put each file in the form its size asks for."""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m ogstores.record_files", description=main.__doc__)
    parser.add_argument("files", nargs="+", type=Path)
    for path in parser.parse_args(argv).files:
        before = stored(path)
        after = write_text(path, read_bytes(path).decode("utf-8"))
        print(f"{before} -> {after.name}" if before != after else f"{after}: unchanged form")
    return 0


def _gzip(data: bytes) -> bytes:
    """`data` gzipped with no file name or time in the header."""
    buffer = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buffer, compresslevel=6, mtime=0) as handle:
        handle.write(data)
    return buffer.getvalue()


if __name__ == "__main__":
    raise SystemExit(main())
