"""Find and remove private trees that nothing refers to any more.

Each partner session works in a private copy of the project under
native-workspaces/<room>/<name>; a copy handed from one session to another is
built under native-transfers/<room>/<id>. A copy that was replaced, a handover
that failed, and one that a stopped service left half built stay on disk for
good unless removed, each the project's size again.

Each room also keeps the git packs of its trees' baselines under
native-baseline-packs/<room> (see baseline_packs). That folder is not a tree
and never listed as one; no tree depends on it, and once a room has no tree
left it only costs space.

An entry is unreferenced when no stored state names it: the event log is
history and does not count, and of the calls only queued and working ones do.
The caller lists entries only while nothing is building one (when the service
starts, or for a room that is stopped). Removal first moves an entry to
native-trash, so its name is free at once, then deletes it at leisure.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
from uuid import UUID, uuid4

from .baseline_packs import ROOT as PACKS
from .room_purge import _erase

BUCKETS = ("native-workspaces", "native-transfers")
TRASH = "native-trash"
EXPORTS = "native-exports"
# A tree entry's name: a session id, a session id and a uuid, or a uuid. Paths are stored as plain JSON text.
REFERENCE = re.compile(r"(native-workspaces|native-transfers)/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
                       r"/([A-Za-z0-9_~.-]+)")


def _room_id(value):
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def entries(runtime_root, room_ids):
    """[(bucket, room, name)] of every entry under these rooms' private-tree folders."""
    runtime_root = Path(runtime_root)
    found = []
    for bucket in BUCKETS:
        for room in sorted(room_ids):
            folder = runtime_root / bucket / room
            if not _room_id(room) or folder.is_symlink() or not folder.is_dir():
                continue
            for child in sorted(os.listdir(folder)):
                found.append((bucket, room, child))
    return found


def idle_packs(runtime_root, room_ids):
    """[room] of these rooms that keep baseline packs and have no private tree left to share them."""
    runtime_root = Path(runtime_root)
    left = {room for _, room, _ in entries(runtime_root, room_ids)}
    return [room for room in sorted(room_ids) if _room_id(room) and room not in left
            and os.path.lexists(runtime_root / PACKS / room)]


def project_paths(runtime_root, bucket, room, name):
    """The folders a partner's CLI may have run in inside one entry (its sessions' working directories)."""
    entry = Path(runtime_root) / bucket / room / name
    found = []
    for candidate in (entry / "project", entry / "receiver" / "project"):
        if candidate.is_dir() and not candidate.is_symlink():
            found.append(str(candidate))
    if entry.is_dir() and not entry.is_symlink():
        for child in sorted(os.listdir(entry)):
            candidate = entry / child / "project"
            if child != "receiver" and candidate.is_dir() and not candidate.is_symlink():
                found.append(str(candidate))
    return found


def move_to_trash(runtime_root, *parts):
    """Move runtime_root/parts... into the trash; False when it is already gone."""
    runtime_root = Path(runtime_root)
    source = runtime_root.joinpath(*parts)
    if not source.exists() and not source.is_symlink():
        return False
    trash = runtime_root / TRASH
    try:
        trash.mkdir(mode=0o700)
    except FileExistsError:
        pass
    if trash.is_symlink() or not trash.is_dir():
        raise OSError("unsafe trash folder")
    os.rename(source, trash / str(uuid4()))
    return True


def leftover_exports(runtime_root, room_ids):
    """[(room, name)] of exports under these rooms; one is used only while a call is being prepared."""
    runtime_root = Path(runtime_root)
    found = []
    for room in sorted(room_ids):
        folder = runtime_root / EXPORTS / room
        if _room_id(room) and folder.is_dir() and not folder.is_symlink():
            found += [(room, name) for name in sorted(os.listdir(folder))]
    return found


def empty_trash(runtime_root, stopped=lambda: False):
    """Delete what the trash holds, without following any link. Returns how many entries went."""
    runtime_root = Path(runtime_root)
    try:
        descriptor = os.open(runtime_root / TRASH, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return 0
    removed = 0
    try:
        device = os.fstat(descriptor).st_dev
        for name in sorted(os.listdir(descriptor)):
            if stopped():
                break
            if _erase(descriptor, name, device):
                removed += 1
    finally:
        os.close(descriptor)
    return removed
