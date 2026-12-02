"""Atomic directory exchange on supported filesystems."""

from __future__ import annotations

import ctypes
import errno
import os
from pathlib import Path


# From <linux/fcntl.h> and renameat2(2): resolve both paths against the
# working directory, and exchange them rather than overwrite.
_AT_FDCWD = -100
_RENAME_EXCHANGE = 2


def exchange(a: Path, b: Path) -> bool:
    """Swap two paths atomically; False where the platform or filesystem cannot.

    ENOSYS is a kernel without renameat2, EINVAL a filesystem without the
    exchange flag, and EOPNOTSUPP a filesystem that refuses it: each means
    an unavailable exchange rather than an unexpected error.
    """
    try:
        renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    except (AttributeError, OSError):
        return False
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    if renameat2(_AT_FDCWD, os.fsencode(a), _AT_FDCWD, os.fsencode(b), _RENAME_EXCHANGE) == 0:
        return True
    code = ctypes.get_errno()
    if code in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
        return False
    raise OSError(code, os.strerror(code), str(a), None, str(b))
