"""When this computer last started.

No process outlives a restart, so work that began before then cannot still be
running, whatever its own records failed to confirm. Unknown means None: the
caller then keeps whatever caution it had without this answer.
"""
from __future__ import annotations

import ctypes
import ctypes.util
from pathlib import Path
import sys
import time


class _Timeval(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_int32)]


def _darwin() -> float | None:
    library = ctypes.util.find_library("c")
    if library is None:
        return None
    libc = ctypes.CDLL(library, use_errno=True)
    value = _Timeval()
    size = ctypes.c_size_t(ctypes.sizeof(value))
    if libc.sysctlbyname(b"kern.boottime", ctypes.byref(value), ctypes.byref(size), None, ctypes.c_size_t(0)) != 0:
        return None
    return value.tv_sec + value.tv_usec / 1_000_000


def _linux() -> float | None:
    for line in Path("/proc/stat").read_text(encoding="ascii").splitlines():
        if line.startswith("btime "):
            return float(line.split()[1])
    return None


def booted_at() -> float | None:
    try:
        value = _darwin() if sys.platform == "darwin" else _linux() if sys.platform.startswith("linux") else None
    except (OSError, ValueError, AttributeError):
        return None
    if value is None or not 0 < value <= time.time():
        return None
    return value
