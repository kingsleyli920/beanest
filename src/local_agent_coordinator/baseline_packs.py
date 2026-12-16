"""A room's baseline packs: a new private tree clones them instead of compressing the project again.

Every private tree is a git repository whose one commit is the host's
baseline. git add compresses each file of the project into the tree's own
.git, so each partner session, each handed-over copy and each replaced tree
cost most of the project's size again, however few files differ.

The room keeps the packs of earlier baselines under
native-baseline-packs/<room>/<object format>. A new tree clones them into its
own objects/pack before git add, so add finds every unchanged file's object
there and writes only what is new; that is packed and cloned back for the next
tree. Each tree's .git stays a whole repository of its own: git in the tree,
a partner's commits and gc behave as in any repository, and the store can go
at any time without harm to a tree. On a volume that cannot clone, the packs
are copied byte for byte.

The store holds trees and blobs, never a commit: no tree shows another's
baseline. It grows only by what changes. Once it holds more than MAX_PACKS
packs, all but the largest are merged into one; once it holds more than twice
what the newest baseline needs, plus SLACK, it is rewritten as exactly that.

The first tree of a room writes every file straight into one pack. For a
project of COMPRESS_ONCE bytes or more, trees prepared meanwhile wait for it
instead of compressing the same files; smaller projects do not wait.
"""
from __future__ import annotations

import errno
import fcntl
import os
from pathlib import Path
import re
import stat
import time
from uuid import uuid4

from . import file_clone

ROOT = "native-baseline-packs"
MAX_PACKS = 8
SLACK = 64 * 1024 * 1024
COMPRESS_ONCE = 64 * 1024 * 1024
_HASH_BYTES = {"sha1": 20, "sha256": 32}
# A pack counts only once its index is in place, so the index is written last and removed first.
_PARTS = (".pack", ".rev", ".idx")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


class Store:
    """One room's packs for one object format; acquire() before reading or changing it."""

    def __init__(self, root, object_format):
        self.root = root
        self.folder = root / object_format
        self.hash_bytes = _HASH_BYTES[object_format]
        self._name = re.compile(r"pack-[0-9a-f]{%d}" % (2 * self.hash_bytes))
        self._lock = None

    # The lock: each tree's preparation holds it while it reads or changes the store.

    def acquire(self, cancelled):
        """Wait for the room's store; cancelled() raises to give up waiting."""
        if self._lock is not None:
            return
        descriptor = os.open(self.root / "lock", os.O_RDWR | os.O_CREAT | _NOFOLLOW, 0o600)
        try:
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    cancelled()
                    time.sleep(0.01)
            self.folder.mkdir(mode=0o700, exist_ok=True)
            if self.folder.is_symlink() or not self.folder.is_dir():
                raise OSError(errno.ENOTDIR, "unsafe baseline pack folder", str(self.folder))
            self._sweep()
        except BaseException:
            os.close(descriptor)
            raise
        self._lock = descriptor

    def release(self):
        if self._lock is not None:
            os.close(self._lock)
            self._lock = None

    def _sweep(self):
        # What a stopped process left half written (temporaries, parts whose index never came)
        # and a pack that does not end as its index says: a tree that took it would be broken.
        complete = {name[:-4] for name in os.listdir(self.folder) if name.endswith(".idx")}
        for stem in sorted(complete):
            if not self._intact(self.folder, stem):
                os.unlink(self.folder / (stem + ".idx"))
                complete.discard(stem)
        for name in os.listdir(self.folder):
            stem, suffix = os.path.splitext(name)
            if name.startswith(".tmp-") or suffix in _PARTS and stem not in complete:
                os.unlink(self.folder / name)

    # Reading and writing packs.

    def packs(self):
        """{name: bytes} of the store's complete packs."""
        found = {}
        for name in os.listdir(self.folder):
            stem = name[:-4]
            if name.endswith(".idx") and self._name.fullmatch(stem) and self._intact(self.folder, stem):
                try:
                    found[stem] = os.lstat(self.folder / (stem + ".pack")).st_size
                except OSError:
                    continue
        return found

    def _intact(self, folder, stem):
        try:
            return self._consistent(folder, stem)
        except OSError:
            return False

    def _consistent(self, folder, stem):
        # A pack ends with its checksum, and its index repeats that checksum just before its own.
        size = self.hash_bytes
        with open(folder / (stem + ".pack"), "rb", opener=_reader) as pack, \
                open(folder / (stem + ".idx"), "rb", opener=_reader) as index:
            for stream in (pack, index):
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    return False
            pack.seek(-size, os.SEEK_END)
            index.seek(-2 * size, os.SEEK_END)
            return pack.read(size) == index.read(size)

    def reuse(self, pack_folder):
        """Clone every pack of the store into a new tree's objects/pack. Returns the names cloned."""
        cloned = []
        for stem in sorted(self.packs()):
            try:
                for suffix in _PARTS:
                    source = self.folder / (stem + suffix)
                    if suffix == ".rev" and not source.exists():
                        continue
                    _clone(source, pack_folder / (stem + suffix))
                cloned.append(stem)
            except OSError:
                _remove(pack_folder, stem)
        return cloned

    def _add(self, pack_folder, stem):
        if self._intact(self.folder, stem):
            return
        _remove(self.folder, stem)  # A damaged copy under the same name gives way to this one.
        for suffix in _PARTS:
            source = pack_folder / (stem + suffix)
            if suffix == ".rev" and not source.exists():
                continue
            temporary = self.folder / (".tmp-" + str(uuid4()))
            try:
                _clone(source, temporary)
                os.replace(temporary, self.folder / (stem + suffix))
            finally:
                temporary.unlink(missing_ok=True)

    def pack_new(self, git, objects, head):
        """After the baseline commit: pack what the tree wrote loose, all but the commit.

        git(*arguments, input_bytes=None) runs git in the tree and raises when
        git fails. This touches only the tree, so it needs no lock.
        """
        loose = [oid for oid in _loose(objects, self.hash_bytes) if oid != head]
        if loose:
            git("-c", "pack.compression=1", "pack-objects", "-q", "--window=0", str(objects / "pack" / "pack"),
                input_bytes="".join(oid + "\n" for oid in loose).encode("ascii"))
            git("prune-packed", "-q")

    def publish(self, git, objects, head):
        """After pack_new: give the store the tree's packs.

        If the store is then over its bounds, the tree rewrites what it holds,
        and the store takes that in place of the packs the tree held too; a pack
        another tree added meanwhile stays. Whatever fails, the tree is left
        holding every object it held, or every object its commit needs.
        """
        pack_folder = objects / "pack"
        mine = {name[:-4] for name in os.listdir(pack_folder) if name.endswith(".idx") and self._name.fullmatch(name[:-4])}
        for stem in sorted(mine):
            try:
                self._add(pack_folder, stem)
            except OSError:
                continue
        stored = self.packs()
        held = {stem: size for stem, size in stored.items() if stem in mine}
        total = sum(stored.values())
        # Only a store past SLACK can be past its bound, so a small one is not measured.
        if total > SLACK and total > 2 * int(git("rev-list", "--objects", "--disk-usage", "HEAD").strip()) + SLACK:
            # Mostly versions no baseline holds any more: keep exactly this baseline's objects.
            listed = git("rev-list", "--objects", "--no-object-names", "HEAD").split()
            kept = "pack-" + git("-c", "pack.compression=1", "pack-objects", "-q", "--window=0", str(pack_folder / "pack"),
                                 input_bytes="".join(oid + "\n" for oid in listed if oid != head).encode("ascii")).strip()
            dropped, given_up = mine - {kept}, set(held) - {kept}
        elif len(stored) > MAX_PACKS and len(held) > 2:
            # Many small packs, one per change: merge all but the largest.
            largest = max(held, key=lambda stem: (held[stem], stem))
            merged = sorted(set(held) - {largest})
            kept = "pack-" + git("pack-objects", "-q", "--stdin-packs", str(pack_folder / "pack"),
                                 input_bytes="".join(stem + ".pack\n" for stem in merged).encode("ascii")).strip()
            dropped = given_up = set(merged) - {kept}
        else:
            return
        for stem in dropped:
            _remove(pack_folder, stem)
        # The tree no longer holds the packs it dropped: it must still hold everything its commit needs.
        git("fsck", "--connectivity-only", "--no-dangling", "--no-progress")
        self._add(pack_folder, kept)
        for stem in given_up:
            _remove(self.folder, stem)


def open_store(root, object_format):
    """The room's store for this object format, or None when there is no safe folder for one."""
    if root is None or object_format not in _HASH_BYTES:
        return None
    root = Path(root)
    try:
        for folder in (root.parent, root):
            try:
                folder.mkdir(mode=0o700)
            except FileExistsError:
                pass
            if folder.is_symlink() or not folder.is_dir():
                return None
    except OSError:
        return None
    return Store(root, object_format)


def _reader(path, flags):
    return os.open(path, flags | _NOFOLLOW)


def _clone(source, target):
    """target as a clone of source, or a byte copy where the volume cannot clone."""
    descriptor = os.open(source, os.O_RDONLY | _NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(errno.EINVAL, "not a file", str(source))
        if file_clone.clone_fd(descriptor, None, target):
            return
        output = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o444)
        try:
            while chunk := os.read(descriptor, 1 << 20):
                view = memoryview(chunk)
                while view:
                    view = view[os.write(output, view):]
            os.fsync(output)
        except BaseException:
            os.close(output)
            os.unlink(target)
            raise
        os.close(output)
    finally:
        os.close(descriptor)


def _remove(folder, stem):
    for suffix in (".idx", ".rev", ".pack"):
        try:
            os.unlink(folder / (stem + suffix))
        except FileNotFoundError:
            pass


def _loose(objects, hash_bytes):
    """Every loose object id under a git objects folder."""
    found = []
    rest = 2 * hash_bytes - 2
    for prefix in sorted(os.listdir(objects)):
        if len(prefix) != 2 or not all(char in "0123456789abcdef" for char in prefix):
            continue
        for name in os.listdir(objects / prefix):
            if len(name) == rest and all(char in "0123456789abcdef" for char in name):
                found.append(prefix + name)
    return found
