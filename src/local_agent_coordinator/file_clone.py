"""Copy-on-write file clones, where the file system offers them.

A partner's private copy holds the whole project, and so does each parallel
session's and each handed-over copy. Written byte by byte, every one of them
costs the project's full size on disk again. On APFS a clone shares the
source's storage until either side changes, so a copy costs almost nothing.

Only macOS's fclonefileat(2) is used. Anywhere else, or when the two files are
on different volumes, clone_fd() answers False and the caller copies bytes as
before. A clone carries the source's mode, times and extended attributes;
callers set what a fresh copy should have.
"""
from __future__ import annotations

import errno
import os
import sys

_CLONE_NOFOLLOW = 0x0001
_CLONE_NOOWNERCOPY = 0x0002
_AT_FDCWD = -2  # macOS

_clone = _list_attributes = None
if sys.platform == "darwin":
    try:
        import ctypes
        _system = ctypes.CDLL(None, use_errno=True)
        _clone = _system.fclonefileat
        _clone.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
        _clone.restype = ctypes.c_int
        _list_attributes = _system.flistxattr
        _list_attributes.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int)
        _list_attributes.restype = ctypes.c_ssize_t
    except (ImportError, OSError, AttributeError):
        _clone = _list_attributes = None

# A file system or a pair of volumes that cannot clone says so with these; the caller copies instead.
_UNSUPPORTED = {errno.ENOTSUP, errno.EXDEV, errno.ENOSYS, errno.EINVAL, getattr(errno, "EOPNOTSUPP", errno.ENOTSUP)}


def available() -> bool:
    return _clone is not None


def clone_fd(source: int, directory: int | None, name) -> bool:
    """Create name (in the folder open as directory, or a path when None) as a clone of the open file source.

    True when it was cloned; False when this system or volume cannot clone, and
    nothing was created. An existing name raises FileExistsError, as O_EXCL would.
    """
    if _clone is None:
        return False
    target = os.fsencode(name)
    if _clone(source, _AT_FDCWD if directory is None else directory, target, _CLONE_NOFOLLOW | _CLONE_NOOWNERCOPY) == 0:
        return True
    code = ctypes.get_errno()
    if code == errno.EEXIST:
        raise FileExistsError(code, os.strerror(code), os.fsdecode(target))
    if code in _UNSUPPORTED:
        return False
    raise OSError(code, os.strerror(code), os.fsdecode(target))


def attribute_names(descriptor: int) -> frozenset[str] | None:
    """The extended attributes an open file carries; None where they cannot be read."""
    if _list_attributes is None:
        return None
    size = _list_attributes(descriptor, None, 0, 0)
    if size < 0:
        return None
    if size == 0:
        return frozenset()
    buffer = ctypes.create_string_buffer(size)
    size = _list_attributes(descriptor, buffer, size, 0)
    if size < 0:
        return None
    return frozenset(os.fsdecode(name) for name in buffer.raw[:size].split(b"\0") if name)
