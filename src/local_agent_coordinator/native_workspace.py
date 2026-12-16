"""Private native working trees and explicit B/S/D handoff.

Inputs are verified exports from FolderWorkspace, never a user's source tree.
Working directories prevent accidental peer overwrites; they are not a sandbox
for a CLI running with Full Access. Only the host imports authorized changes.
"""
from __future__ import annotations

import base64
import codecs
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from uuid import uuid4

from . import file_clone
from .baseline_packs import COMPRESS_ONCE as _COMPRESS_ONCE, open_store as _pack_store
from .folder_workspace import _excluded
from .project_catalog import _SECRET, _open_absolute


class NativeWorkspaceError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


PREVIEW_BYTES = 64 * 1024


def unavailable_preview(reason, *, exists=None):
    return {"available": False, "exists": exists, "reason": reason, "sha256": None,
            "bytes": None, "content": None, "text": False, "truncated": False}


def preview_stream(stream, sha256, size, *, text_hint=True):
    """Bound retained text, while classifying the complete verified file."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    prefix, text, sensitive, tail, read = bytearray(), text_hint is not False, False, "", 0
    digest = hashlib.sha256()
    while chunk := stream.read(256 * 1024):
        read += len(chunk)
        digest.update(chunk)
        prefix.extend(chunk[:max(0, PREVIEW_BYTES - len(prefix))])
        if text:
            try:
                decoded = decoder.decode(chunk)
                text = not any(ord(char) < 32 and char not in "\r\n\t" for char in decoded)
                sensitive = sensitive or bool(_SECRET.search(tail + decoded))
                tail = decoded[-16384:]
            except UnicodeError:
                text = False
    if text:
        try:
            sensitive = sensitive or bool(_SECRET.search(tail + decoder.decode(b"", final=True)))
        except UnicodeError:
            text = False
    if read != size or digest.hexdigest() != sha256:
        return unavailable_preview("changed")
    if sensitive:
        return unavailable_preview("sensitive_content")
    return {"available": True, "exists": True, "sha256": sha256, "bytes": size,
            "content": bytes(prefix).decode("utf-8", errors="ignore") if text else None,
            "text": text, "truncated": text and size > PREVIEW_BYTES}


def change_preview(manifest, name):
    """Read only an exact currently recorded private diagnostic, without writes."""
    name = _path(name)
    if len(name) > 1024:
        raise NativeWorkspaceError("invalid_native_path")
    if not isinstance(manifest, dict) or any(not isinstance(manifest.get(field, []), list)
                                             for field in ("blocked", "conflicts")):
        raise NativeWorkspaceError("invalid_native_manifest")
    if any(_excluded(part) == "sensitive_path" for part in name.split("/")):
        raise NativeWorkspaceError("native_change_path_refused")
    if not any(isinstance(issue, dict) and issue.get("path") == name
               for field in ("blocked", "conflicts") for issue in manifest.get(field, [])):
        raise NativeWorkspaceError("native_change_not_found")
    from . import room_media
    stream = None
    try:
        root = _directory(manifest["project"])
        path = _file(root, name)
        stream, metadata = room_media.open_verified(path)
        result = preview_stream(stream, metadata["sha256"], metadata["bytes"])
        # The hash and retained preview must describe the same stable inode.
        # Reopen ancestors without following links to detect path replacement.
        parent = _open_absolute(path.parent)
        try:
            after = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        finally:
            os.close(parent)
        if (room_media._identity(os.fstat(stream.fileno())) != metadata["identity"]
                or room_media._identity(after) != metadata["identity"]):
            return unavailable_preview("changed")
        return result
    except room_media.MediaError as error:
        if error.code == "media_changed":
            return unavailable_preview("changed")
        if error.code == "media_unsafe_path":
            return unavailable_preview("unsafe_path")
        # Confirm absence through no-follow ancestors; an unreadable path is
        # unknown, never a claimed deletion.
        try:
            parent = _open_absolute(path.parent)
            try:
                os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            finally:
                os.close(parent)
        except FileNotFoundError:
            return unavailable_preview("not_present", exists=False)
        except OSError:
            pass
        return unavailable_preview("unreadable")
    except NativeWorkspaceError:
        return unavailable_preview("unsafe_path")
    except (OSError, KeyError, TypeError, ValueError):
        return unavailable_preview("unreadable")
    finally:
        if stream is not None:
            stream.close()


_CONTROL = re.compile(r"[\x00-\x1f]")


def _path(value):
    if (not isinstance(value, str) or not value or "\\" in value
            or value.startswith("/") or _CONTROL.search(value)
            or any(part in {"", ".", ".."} or part.casefold() == ".git" for part in value.split("/"))):
        raise NativeWorkspaceError("invalid_native_path")
    return value


def _entries(manifest):
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), list):
        raise NativeWorkspaceError("invalid_native_manifest")
    result, folded = {}, set()
    for entry in manifest["files"]:
        if (not isinstance(entry, dict) or type(entry.get("bytes")) is not int
                or entry["bytes"] < 0 or type(entry.get("text")) is not bool
                or not isinstance(entry.get("sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
                or entry.get("executable") is not None and type(entry["executable"]) is not bool):
            raise NativeWorkspaceError("invalid_native_manifest")
        name = _path(entry.get("path"))
        if name.casefold() in folded:
            raise NativeWorkspaceError("invalid_native_manifest")
        result[name] = dict(entry)
        folded.add(name.casefold())
    return result


def _directory(path):
    path = Path(path)
    if not path.is_absolute():
        raise NativeWorkspaceError("invalid_native_directory")
    for parent in (path, *path.parents):
        if parent.is_symlink():
            raise NativeWorkspaceError("invalid_native_directory")
    if not path.is_dir():
        raise NativeWorkspaceError("invalid_native_directory")
    return path


def _file(root, name, checked=None):
    name = _path(name)
    base = str(root)
    # The root and every parent directory are refused as symlinks. One tree
    # walk may share its checked directories, never another call's results.
    parents = [""] + ["/".join(name.split("/")[:index]) for index in range(1, name.count("/") + 1)]
    for parent in parents:
        if checked is not None and parent in checked:
            continue
        if os.path.islink(os.path.join(base, parent) if parent else base):
            raise NativeWorkspaceError("native_symlink_refused")
        if checked is not None:
            checked.add(parent)
    if os.path.islink(os.path.join(base, name)):
        raise NativeWorkspaceError("native_symlink_refused")
    return root / name


# Recovery audits re-read whole private trees on every UI poll. Reuse a digest
# only while the file's identity, size, mtime and ctime are all unchanged.
_DIGESTS = {}


def _file_digest(path):
    before = os.stat(path)
    key = (str(path), before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
    sha = _DIGESTS.get(key)
    if sha is not None:
        return sha
    with path.open("rb") as stream:
        sha = hashlib.file_digest(stream, "sha256").hexdigest()
        after = os.fstat(stream.fileno())
    if (after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) == key[2:]:
        if len(_DIGESTS) >= 200_000:
            _DIGESTS.clear()
        _DIGESTS[key] = sha
    return sha


def pending_blocked(manifest, canonical):
    """Project old import/conflict warnings against current shared file bytes.

    This is display evidence, not an import or an ownership decision. The
    persisted manifest remains intact, and unknown evidence stays visible.
    """
    blocked = manifest.get("blocked", [])
    conflicts = manifest.get("conflicts", [])
    if any(not isinstance(items, list) or not all(isinstance(issue, dict) for issue in items)
           for items in (blocked, conflicts)):
        raise NativeWorkspaceError("invalid_native_manifest")
    try:
        root = _directory(manifest["project"])
    except (NativeWorkspaceError, OSError, KeyError, TypeError, ValueError):
        root = None
    observed = {}
    def evidence(name):
        expected = canonical.get(name) if isinstance(canonical, dict) and isinstance(name, str) else None
        if not isinstance(expected, str) or re.fullmatch(r"[0-9a-f]{64}", expected) is None:
            expected = None
        if isinstance(name, str) and name in observed:
            return observed[name], expected
        actual = None
        if root is not None:
            try:
                path = _file(root, name)
                before = path.stat()
                if stat.S_ISREG(before.st_mode):
                    actual_sha = _file_digest(path)
                    after = _file(root, name).stat()
                    if all(getattr(before, key) == getattr(after, key) for key in
                           ("st_dev", "st_ino", "st_mode", "st_size", "st_mtime_ns", "st_ctime_ns")):
                        actual = actual_sha
            except (NativeWorkspaceError, OSError, TypeError, ValueError):
                pass
        if isinstance(name, str):
            observed[name] = actual
        return actual, expected

    pending_conflicts, resolved = [], set()
    for conflict in conflicts:
        name = conflict.get("path")
        actual, expected = evidence(name)
        # These conflict kinds record competing content versions, not mode or
        # ownership decisions. Equal current bytes settle only their display.
        if (conflict.get("kind") in {"concurrent_changes", "source_handoff"}
                and actual is not None and actual == expected):
            resolved.add(name)
        else:
            pending_conflicts.append({"path": name, "reason": "native_merge_conflict",
                **{key: conflict[key] for key in ("kind", "baseline_sha256", "source_sha256", "candidate_sha256")
                   if key in conflict}, "sha256": actual, "canonical_sha256": expected})
    pending, published = [], 0
    for issue in blocked:
        name = issue.get("path")
        actual, expected = evidence(name)
        # Equal bytes settle only the old "not owned" import warning. A mode
        # or coordination conflict needs its own evidence, even for equal bytes.
        if ((issue.get("reason") == "native_path_not_owned" and actual is not None and actual == expected)
                or issue.get("reason") == "native_unresolved_conflict" and isinstance(name, str) and name in resolved):
            published += 1
        else:
            pending.append({**issue, "sha256": actual, "canonical_sha256": expected})
    return {"blocked": pending, "conflicts": pending_conflicts, "published_count": published}


def signature_paths(manifest, extra_names=()):
    """The absolute paths tree_signature() lstat()s for one private tree: its
    root, Git's untracked-file inputs, every baseline file, the named extra
    files, and every folder holding any of them. Unvalidated: only stat()ed."""
    root = str(manifest["project"])
    names = {"", ".git/index", ".git/HEAD", ".git/info/exclude"}
    listed = [entry.get("path") for entry in manifest.get("files", []) if isinstance(entry, dict)]
    for name in listed + list(extra_names):
        if not isinstance(name, str) or not name:
            continue
        names.add(name)
        parts = name.split("/")
        names.update("/".join(parts[:index]) for index in range(1, len(parts)))
    return tuple(os.path.join(root, name) if name else root for name in sorted(names))


def tree_signature(paths):
    """A cheap stand-in for "this private tree has not moved", for display
    caches only. It changes on an in-place edit, a mode change, an entry added
    to or removed from a known folder, and staging; it can miss a new file
    inside a folder holding no listed path. It uses the same identity, size,
    mtime and ctime that _file_digest trusts. It never replaces
    collect_changes: anything that imports, carries or permits work re-reads
    the tree."""
    digest = hashlib.sha256()
    for path in paths:
        try:
            info = os.lstat(path)
            row = (f"{path}\0{info.st_dev}\0{info.st_ino}\0{info.st_mode}\0{info.st_size}"
                   f"\0{info.st_mtime_ns}\0{info.st_ctime_ns}\n")
        except OSError as error:
            row = f"{path}\0!{error.errno}\n"
        digest.update(row.encode("utf-8", "surrogateescape"))
    return digest.hexdigest()


def _cancelled(callback):
    if callback is not None and callback():
        raise NativeWorkspaceError("native_preparation_cancelled")


def _verified_clone(descriptor, temporary, entry, cancelled):
    """Clone the open file into temporary and check the clone holds entry's bytes.

    False when this volume cannot clone (nothing created). A clone is the
    source's bytes at one instant, so the clone itself is what gets verified.
    """
    if not file_clone.clone_fd(descriptor, None, temporary):
        return False
    try:
        _cancelled(cancelled)
        with open(temporary, "rb", opener=lambda name, flags: os.open(name, flags | getattr(os, "O_NOFOLLOW", 0))) as stream:
            size = os.fstat(stream.fileno()).st_size
            sha = hashlib.file_digest(stream, "sha256").hexdigest() if size == entry["bytes"] else None
        _cancelled(cancelled)
        if size != entry["bytes"] or sha != entry["sha256"]:
            raise NativeWorkspaceError("native_export_changed")
    except BaseException:
        os.unlink(temporary)
        raise
    return True


def _copy_verified(source, destination, entry, cancelled=None):
    source_path = _file(source, entry["path"])
    destination_path = _file(destination, entry["path"])
    destination_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(source_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    digest, size = hashlib.sha256(), 0
    temporary = destination_path.with_name(".beanest-copy-" + str(uuid4()))
    created = False
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise NativeWorkspaceError("invalid_native_file")
        # On APFS the copy shares the source's storage: a private copy of an
        # unchanged project costs next to nothing until someone changes a file.
        created = _verified_clone(descriptor, temporary, entry, cancelled)
        if created:
            # A clone keeps the source's times; a copy reads as written now, as a byte copy did.
            os.utime(temporary)
        else:
            output = temporary.open("xb")
            created = True
            with os.fdopen(descriptor, "rb") as stream, output:
                descriptor = None
                while chunk := stream.read(256 * 1024):
                    _cancelled(cancelled)
                    size += len(chunk)
                    digest.update(chunk)
                    output.write(chunk)
                after = os.fstat(stream.fileno())
            if (size != entry["bytes"] or digest.hexdigest() != entry["sha256"]
                    or (before.st_ino, before.st_size, before.st_mtime_ns)
                    != (after.st_ino, after.st_size, after.st_mtime_ns)):
                raise NativeWorkspaceError("native_export_changed")
        temporary.chmod(0o700 if entry.get("executable") else 0o600)
        os.replace(temporary, destination_path)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if created:
            temporary.unlink(missing_ok=True)


# Smaller files cost little on disk; leaving them alone keeps the pass short.
SHARE_MIN_BYTES = 64 * 1024
_SHARED_MARK = "storage-shared"
# macOS puts this on every file an app's process writes, the stored versions included.
_OWN_ATTRIBUTES = frozenset({"com.apple.provenance"})


def storage_shared(workspace):
    """Whether this private tree's unchanged files already share the stored versions' storage.

    A tree prepared by this version is made of clones from the start; an older
    one is marked once share_unchanged has been through it.
    """
    try:
        return (_directory(workspace).parent / _SHARED_MARK).is_file()
    except (NativeWorkspaceError, OSError):
        return False


def _mark_shared(root):
    try:
        (root.parent / _SHARED_MARK).open("x").close()
    except FileExistsError:
        pass


def share_unchanged(workspace, manifest, stored, cancelled=None, *, minimum=SHARE_MIN_BYTES):
    """Let this tree's unchanged files share storage with the stored versions; no reader can tell.

    A tree an older version prepared holds a full byte copy of the project, and
    its baseline objects another one. stored(sha256, size) opens the stored
    version with those bytes (a read-only descriptor, or None). Each regular,
    singly linked file of at least minimum bytes that holds exactly its
    baseline's bytes, and carries no extended attribute but macOS's own, is
    replaced by a clone of the stored version: checked to hold the same bytes,
    given the file's mode and times. Every baseline object likewise. A file
    changed meanwhile, a partner's own edit, and anything that fails stay as
    they are; where the volume cannot clone, nothing changes. The caller keeps
    the tree's own partner from running meanwhile. Returns {"files", "bytes"}
    replaced, and marks the tree so later preparations skip it.
    """
    root = _directory(workspace)
    replaced = {"files": 0, "bytes": 0}
    if not file_clone.available():
        return replaced
    entries = _entries(manifest)
    targets, checked = [], set()
    for name, entry in sorted(entries.items()):
        if entry["bytes"] >= minimum:
            try:
                targets.append((_file(root, name, checked), entry))
            except NativeWorkspaceError:
                continue
    store = root.parent / "baseline-objects"
    if store.is_dir() and not store.is_symlink():
        for sha, entry in sorted({entry["sha256"]: entry for entry in entries.values()}.items()):
            if entry["bytes"] >= minimum:
                targets.append((store / sha, entry))
    for path, entry in targets:
        _cancelled(cancelled)
        try:
            if _share_one(path, entry, stored, cancelled):
                replaced["files"] += 1
                replaced["bytes"] += entry["bytes"]
        except OSError:
            continue
    _mark_shared(root)
    return replaced


def _share_one(path, entry, stored, cancelled):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        before = os.fstat(descriptor)
        attributes = file_clone.attribute_names(descriptor)
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size != entry["bytes"]
                or attributes is None or not attributes <= _OWN_ATTRIBUTES):
            return False
        with os.fdopen(os.dup(descriptor), "rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != entry["sha256"]:
                return False
    finally:
        os.close(descriptor)
    _cancelled(cancelled)
    source = stored(entry["sha256"], entry["bytes"])
    if source is None:
        return False
    temporary = path.with_name(".beanest-share-" + str(uuid4()))
    try:
        try:
            if not _verified_clone(source, temporary, entry, cancelled):
                return False
        except NativeWorkspaceError as error:
            if error.code == "native_preparation_cancelled":
                raise
            return False  # The stored version does not hold these bytes: keep the file.
        finally:
            os.close(source)
        os.chmod(temporary, stat.S_IMODE(before.st_mode))
        os.utime(temporary, ns=(before.st_atime_ns, before.st_mtime_ns))
        latest = os.lstat(path)
        if ((latest.st_dev, latest.st_ino, latest.st_size, latest.st_mtime_ns, latest.st_ctime_ns)
                != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)):
            return False  # Changed while it was read: it stays the writer's.
        os.replace(temporary, path)
        return True
    finally:
        temporary.unlink(missing_ok=True)


def _git(root, *args, binary=False, input_bytes=None, seconds=60, cancelled=None):
    # This is an internal baseline in a new private tree, not a game commit.
    # No inherited repository variables, user hooks, filters or templates run.
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    git_directory = root / ".git"
    if git_directory.is_symlink() or git_directory.exists() and not git_directory.is_dir():
        raise NativeWorkspaceError("invalid_native_repository")
    process = subprocess.Popen(["git", "--no-optional-locks", "-C", str(root),
        "--git-dir", str(git_directory), "--work-tree", str(root), "-c", "core.hooksPath=" + os.devnull,
        "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false", *args], env=environment,
        stdin=subprocess.DEVNULL if input_bytes is None else subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    deadline = time.monotonic() + seconds
    pending = input_bytes
    try:
        while True:
            try:
                output, _ = process.communicate(pending, timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                pending = None  # Already being written; communicate() keeps sending it.
                _cancelled(cancelled)
                if time.monotonic() >= deadline:
                    raise NativeWorkspaceError("native_baseline_failed") from None
    finally:
        if process.returncode is None:
            # Whatever git started goes too: it would hold the pipes open until it ended.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                process.kill()
            process.communicate()
    if process.returncode:
        raise NativeWorkspaceError("native_baseline_failed")
    return output if binary else output.decode("utf-8")


# git add reads and hashes every file of the project; a large project needs more than a minute.
_GIT_BYTES_PER_SECOND = 16 * 1024 * 1024
_BASELINE_IDENTITY = ("-c", "user.name=Beanest", "-c", "user.email=workspace@example.invalid")


def _baseline(project, size, packs, cancelled):
    """Commit the new tree's files as its one baseline commit; returns the commit id.

    packs, the room's native-baseline-packs folder, lets the tree start from
    the packs earlier trees left there (see the baseline_packs module) instead of
    compressing every file again. Without it the tree is made as it always was.
    """
    seconds = 60 + size // _GIT_BYTES_PER_SECOND

    def git(*args, input_bytes=None):
        return _git(project, *args, input_bytes=input_bytes, seconds=seconds, cancelled=cancelled)

    git("-c", "init.templateDir=", "init", "-q")
    store = None
    if packs is not None:
        try:
            store = _pack_store(packs, git("rev-parse", "--show-object-format").strip())
        except NativeWorkspaceError as error:
            if error.code == "native_preparation_cancelled":
                raise
    if store is None:
        git("add", "--all", "--force", "--", ".")
        git(*_BASELINE_IDENTITY, "commit", "-qm", "Private workspace baseline", "--allow-empty")
        return git("rev-parse", "HEAD").strip()
    objects = project / ".git" / "objects"
    try:
        try:
            store.acquire(lambda: _cancelled(cancelled))
            reused = store.reuse(objects / "pack")
        except OSError:
            store.release()
            store, reused = None, []
        if store is not None and (reused or size < _COMPRESS_ONCE):
            # The tree holds its own clones now, or the project is small enough to compress
            # more than once: other trees of the room may use the store meanwhile.
            store.release()
        if reused:
            git("add", "--all", "--force", "--", ".")
        else:
            # Nothing to start from: every file goes straight into one pack. A large project is
            # compressed once: other trees of the room wait for it rather than compress the same files.
            git("-c", "core.bigFileThreshold=1", "-c", "pack.compression=1", "add", "--all", "--force", "--", ".")
        # Background maintenance would repack what the store shares into a pack of the tree's own.
        git("-c", "maintenance.auto=false", "-c", "gc.auto=0", *_BASELINE_IDENTITY,
            "commit", "-qm", "Private workspace baseline", "--allow-empty")
        head = git("rev-parse", "HEAD").strip()
        if store is not None:
            try:
                store.pack_new(git, objects, head)
                store.acquire(lambda: _cancelled(cancelled))
                store.publish(git, objects, head)
            except (OSError, ValueError) as error:
                if getattr(error, "code", None) == "native_preparation_cancelled":
                    raise
                # Only sharing failed, as long as the tree still holds what its commit needs.
                git("fsck", "--connectivity-only", "--no-dangling", "--no-progress")
        return head
    finally:
        if store is not None:
            store.release()


def _baseline_store(root):
    store = root.parent / "baseline-objects"
    if not store.exists() and not store.is_symlink():
        store.mkdir(mode=0o700)
    return _directory(store)


def _remember_baseline(root, source, entry, cancelled=None):
    # Native agents own their .git, including GC and object layout. Host CAS
    # bases therefore live alongside the project and use exact captured bytes.
    store = _baseline_store(root)
    target = store / entry["sha256"]
    if target.exists() or target.is_symlink():
        _read_baseline(root, entry)
        return
    renamed = {**entry, "path": entry["sha256"]}
    staging = store / ("capture-" + str(uuid4()))
    staging.mkdir(mode=0o700)
    try:
        _copy_verified(source, staging, entry, cancelled)
        os.replace(staging / entry["path"], target)
        _read_baseline(root, renamed)
    finally:
        shutil.rmtree(staging)


def _read_baseline(root, entry):
    path = _file(_baseline_store(root), entry["sha256"])
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError as error:
        raise NativeWorkspaceError("native_baseline_missing") from error
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise NativeWorkspaceError("invalid_native_file")
        raw = stream.read()
    if len(raw) != entry["bytes"] or hashlib.sha256(raw).hexdigest() != entry["sha256"]:
        raise NativeWorkspaceError("native_baseline_changed")
    return raw


def _save_receipt(root, receipt):
    target = root.parent / "baseline.json"
    temporary = target.with_name(".baseline-" + str(uuid4()))
    try:
        with temporary.open("x") as stream:
            temporary.chmod(0o600)
            json.dump(receipt, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def prepare_workspace(destination, source_directory, source_manifest, *,
                      baseline_directory=None, baseline_manifest=None,
                      candidate_directory=None, candidate_manifest=None,
                      cancelled=None, baseline_packs=None):
    """Copy S; apply D only where B proves it cannot overwrite newer source.

    Conflicting paths keep S. Exact old versions live next to the project for
    the responsible agent to resolve; no user source is changed by this helper.
    baseline_packs is the room's native-baseline-packs folder (see _baseline).
    """
    destination = Path(destination)
    _directory(destination.parent)
    source = _directory(source_directory)
    entries = _entries(source_manifest)
    if (baseline_manifest is None) != (candidate_manifest is None):
        raise NativeWorkspaceError("invalid_native_handoff")
    baseline = _entries(baseline_manifest) if baseline_manifest is not None else {}
    candidate = _entries(candidate_manifest) if candidate_manifest is not None else {}
    old_root = _directory(baseline_directory) if baseline_manifest is not None else None
    candidate_root = _directory(candidate_directory) if candidate_manifest is not None else None
    _cancelled(cancelled)
    destination.mkdir(mode=0o700, exist_ok=False)
    project, handoff = destination / "project", destination / "handoff"
    try:
        project.mkdir(mode=0o700)
        handoff.mkdir(mode=0o700)
        for entry in entries.values():
            _copy_verified(source, project, entry, cancelled)
        conflicts, carried = [], []
        for name in sorted(set(baseline) | set(candidate)):
            before, previous, current = baseline.get(name), candidate.get(name), entries.get(name)
            old_sha = before["sha256"] if before else None
            previous_sha = previous["sha256"] if previous else None
            source_sha = current["sha256"] if current else None
            if old_sha == previous_sha or source_sha == previous_sha:
                continue
            if previous is not None and source_sha == old_sha:
                _copy_verified(candidate_root, project, previous, cancelled)
                entries[name] = previous
                carried.append(name)
                continue
            conflict = {"kind": "source_handoff", "path": name, "baseline_sha256": old_sha,
                        "source_sha256": source_sha, "candidate_sha256": previous_sha}
            for label, root, entry in (("baseline", old_root, before),
                                       ("previous", candidate_root, previous)):
                if entry is not None:
                    target = handoff / label
                    target.mkdir(mode=0o700, exist_ok=True)
                    _copy_verified(root, target, entry, cancelled)
                    conflict[label + "_path"] = str(target / name)
            conflicts.append(conflict)
        _cancelled(cancelled)
        commit = _baseline(project, sum(entry["bytes"] for entry in entries.values()), baseline_packs, cancelled)
        for entry in entries.values():
            _remember_baseline(project, project, entry, cancelled)
        receipt = {"project": str(project), "handoff": str(handoff),
                   "baseline_commit": commit,
                   "files": [entries[key] for key in sorted(entries)],
                   "conflicts": conflicts, "carried_paths": carried}
        _save_receipt(project, receipt)
        _mark_shared(project)  # Its files are clones already wherever the volume can clone.
        return receipt
    except BaseException:
        shutil.rmtree(destination)
        raise


def prepare_retained_workspace(destination, canonical_export, canonical_manifest,
                               source_private, retained_files, *, baseline_packs=None):
    """Create a fresh S baseline, then carry host-audited unpublished D bytes.

    Ownership/conflict authorization belongs to the caller. This boundary
    rechecks the exact S/D binding and preserves S as the CAS baseline, so a
    subsequent sync cannot mistake retained D for replaceable shared bytes.
    Existing source and receiver trees, including their Git data, stay intact.
    """
    canonical = _entries(canonical_manifest)
    canonical_names = {name.casefold(): name for name in canonical}
    source = _directory(source_private)
    if not isinstance(retained_files, list):
        raise NativeWorkspaceError("invalid_native_retained_files")
    retained, seen = [], set()
    for item in retained_files:
        if not isinstance(item, dict):
            raise NativeWorkspaceError("invalid_native_retained_files")
        name = _path(item.get("path"))
        before = canonical.get(name)
        if (name.casefold() in seen or "previous_sha256" not in item
                or canonical_names.get(name.casefold(), name) != name):
            raise NativeWorkspaceError("invalid_native_retained_files")
        seen.add(name.casefold())
        if item.get("previous_sha256") != (before["sha256"] if before else None):
            raise NativeWorkspaceError("native_retained_baseline_changed")
        path = _file(source, name)
        if item.get("deleted") is True:
            # A retained deletion: the source tree must still lack the file.
            if before is None or item.get("sha256") is not None or path.exists() or path.is_symlink():
                raise NativeWorkspaceError("invalid_native_retained_files")
            retained.append({"path": name, "sha256": None, "bytes": 0, "deleted": True})
            continue
        content = item.get("content")
        if (type(item.get("bytes")) is not int or item["bytes"] < 0
                or not isinstance(item.get("sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])):
            raise NativeWorkspaceError("invalid_native_retained_files")
        if isinstance(content, str):
            try:
                raw = content.encode("utf-8")
            except UnicodeError as error:
                raise NativeWorkspaceError("invalid_native_retained_files") from error
            if (len(raw) != item["bytes"]
                    or hashlib.sha256(raw).hexdigest() != item["sha256"]
                    or any(ord(char) < 32 and char not in "\r\n\t" for char in content)):
                raise NativeWorkspaceError("invalid_native_retained_files")
        elif item.get("text") is not False or "content" in item:
            raise NativeWorkspaceError("invalid_native_retained_files")
        # Binary bytes are verified against sha256/bytes when copied below.
        if "executable" in item and type(item["executable"]) is not bool:
            raise NativeWorkspaceError("invalid_native_retained_files")
        executable = item["executable"] if "executable" in item else bool(before.get("executable")) if before else False
        mode = path.stat().st_mode
        if not stat.S_ISREG(mode) or bool(mode & 0o111) != executable:
            raise NativeWorkspaceError("native_retained_mode_changed")
        retained.append({"path": name, "sha256": item["sha256"], "bytes": item["bytes"],
                         "text": isinstance(content, str), "executable": executable})
    # Reuse verified copying, private baseline objects and Git initialization.
    # prepare_workspace owns rollback until it returns; afterwards only this
    # newly created destination can be removed if retained-copy validation fails.
    receipt = prepare_workspace(destination, canonical_export, canonical_manifest, baseline_packs=baseline_packs)
    try:
        project = Path(receipt["project"])
        for entry in retained:
            if entry.get("deleted"):
                if _file(source, entry["path"]).exists():
                    raise NativeWorkspaceError("native_export_changed")
                _file(project, entry["path"]).unlink()
                continue
            _copy_verified(source, project, entry)
            mode = _file(source, entry["path"]).stat().st_mode
            if not stat.S_ISREG(mode) or bool(mode & 0o111) != entry["executable"]:
                raise NativeWorkspaceError("native_retained_mode_changed")
        receipt["retained_paths"] = [entry["path"] for entry in retained]
        receipt["retained_files"] = [{"path": entry["path"], "sha256": entry["sha256"],
            "bytes": entry["bytes"], "previous_sha256": canonical.get(entry["path"], {}).get("sha256")}
            for entry in retained]
        _save_receipt(project, receipt)
        return receipt
    except BaseException:
        shutil.rmtree(destination)
        raise


def carry_changes(workspace, manifest, source_private, source_manifest, files, cancelled=None):
    """Bring another private tree's unpublished changes into this one, in place.

    files are [{path, previous_sha256, sha256}], sha256 None for a deletion. As
    prepare_retained_workspace does against a fresh shared copy, each file is
    carried only onto the published version it was changed from: both trees'
    baselines must hold previous_sha256, and this tree must still hold exactly
    that (no change, no conflict, no other file under the same name ignoring
    case), so nothing newer is overwritten. The source must still hold sha256,
    or still lack a deleted file; the bytes are verified as they are copied.
    A file that does not meet this stays where it is; the source tree is never
    changed. Returns the files this tree now holds as the source does.
    """
    root, source = _directory(workspace), _directory(source_private)
    mine, theirs = _entries(manifest), _entries(source_manifest)
    named = {name.casefold(): name for name in mine}
    unsettled = {item.get("path") for listed in (manifest, source_manifest) for item in listed.get("conflicts", [])}
    carried = []
    for item in files:
        _cancelled(cancelled)
        try:
            name, sha, previous = _path(item.get("path")), item.get("sha256"), item.get("previous_sha256")
            if (sha == previous or named.get(name.casefold(), name) != name or name in unsettled
                    or (mine.get(name) or {}).get("sha256") != previous or (theirs.get(name) or {}).get("sha256") != previous):
                continue
            target, origin = _file(root, name), _file(source, name)
            if origin.exists() or origin.is_symlink():
                if sha is None or not stat.S_ISREG(os.lstat(origin).st_mode) or _file_digest(origin) != sha:
                    continue  # The source changed it again: it stays the source's.
            elif sha is not None:
                continue
            if target.exists() or target.is_symlink():
                if not stat.S_ISREG(os.lstat(target).st_mode):
                    continue
                here = _file_digest(target)
            else:
                here = None
            if here != sha:  # Not carried already (an earlier call of the same task did).
                if here != previous:
                    continue
                if sha is None:
                    target.unlink()
                else:
                    _copy_verified(source, root, {"path": name, "sha256": sha, "bytes": origin.stat().st_size,
                                                  "executable": bool(origin.stat().st_mode & 0o111)}, cancelled)
            carried.append({"path": name, "sha256": sha})
        except NativeWorkspaceError as error:
            if error.code == "native_preparation_cancelled":
                raise
        except OSError:
            continue
    return carried


def collect_changes(workspace, baseline_manifest, allowed_paths, *, resolved_conflicts=()):
    """Read every change to authorized paths; final owner/grant/CAS checks are external.

    A candidate is text {content}, binary {content_base64, text: False} or a
    deletion {deleted: True, sha256: None}; "executable" is present when the
    mode changed, or a new or previously unknown file is executable. Only real
    coordination rules block: a path this task does not own, an unresolved
    conflict. Size never blocks: git and the partner set no limit. Paths the shared copy never holds (build
    and cache folders, credentials such as .env or keys) stay private and are
    reported under "generated", never imported and never a failure.
    """
    root = _directory(workspace)
    entries = _entries(baseline_manifest)
    if not isinstance(allowed_paths, (list, tuple, set)):
        raise NativeWorkspaceError("invalid_native_path")
    allowed = {_path(name) for name in allowed_paths}
    conflicts = {item["path"]: item for item in baseline_manifest.get("conflicts", [])}
    resolved = {_path(name) for name in resolved_conflicts}
    if not resolved <= allowed & set(conflicts):
        raise NativeWorkspaceError("invalid_native_resolution")
    candidates, blocked, generated = [], [], []
    untracked = {_path(name) for name in _git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0") if name}
    checked = set()
    for name in sorted(set(entries) | allowed | untracked):
        before = entries.get(name)
        try:
            path = _file(root, name, checked)
        except NativeWorkspaceError as error:
            # Native tools may link an excluded dependency/cache directory to
            # an existing installation. Never read its target or import it;
            # a captured input or an ordinary source link still stays refused.
            if (error.code == "native_symlink_refused" and before is None
                    and _excluded(name) == "excluded_directory"):
                continue
            raise
        exists = path.exists()
        if exists and before is None and name in allowed and path.is_dir():
            # A task may name a folder as a write path. The folder is not a
            # file to import; each file inside is judged under its own name.
            continue
        if exists and not path.is_file():
            raise NativeWorkspaceError("invalid_native_file")
        if _excluded(name) and (before is None or name in allowed):
            # Never project inputs: build/cache outputs and credentials. Keep
            # their bytes private without importing them or treating a routine
            # native check, or a local .env, as an unauthorized source edit.
            if exists:
                sha = _file_digest(path)
                if before is None or sha != before["sha256"]:
                    sensitive = any(_excluded(part) == "sensitive_path" for part in name.split("/"))
                    generated.append({"path": name, "sha256": sha, "bytes": path.stat().st_size,
                                      **({"reason": "sensitive_path"} if sensitive else {})})
            continue
        if not exists:
            if before is None:
                continue
            sha = None
        else:
            sha = _file_digest(path)
            executable = bool(path.stat().st_mode & 0o111)
            mode_changed = before is not None and before.get("executable") is not None and executable != before["executable"]
            if before and sha == before["sha256"] and not mode_changed:
                continue
        if name not in allowed:
            blocked.append({"path": name, "reason": "native_path_not_owned"})
            continue
        # A file still holding the conflict markers a merge wrote is never
        # published, even when listed as resolved: it is not anyone's version.
        if (name in conflicts and (name not in resolved or conflicts[name].get("markers"))
                and sha == conflicts[name]["candidate_sha256"]):
            blocked.append({"path": name, "reason": "native_unresolved_conflict"})
            continue
        previous = before["sha256"] if before else None
        if sha is None:
            candidates.append({"path": name, "previous_sha256": previous, "sha256": None, "bytes": 0, "deleted": True})
            continue
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != sha:
            raise NativeWorkspaceError("native_export_changed")
        candidate = {"path": name, "previous_sha256": previous, "sha256": sha, "bytes": len(raw)}
        try:
            content = raw.decode("utf-8")
            if any(ord(c) < 32 and c not in "\r\n\t" for c in content):
                raise UnicodeError
            candidate["content"] = content
        except UnicodeError:
            candidate.update(content_base64=base64.b64encode(raw).decode("ascii"), text=False)
        if mode_changed or executable and (before is None or before.get("executable") is None):
            candidate["executable"] = executable
        candidates.append(candidate)
    return {"files": candidates, "blocked": blocked, **({"generated": generated} if generated else {})}


def import_file(candidate):
    """The shared-copy import form of one collect_changes candidate."""
    item = {"path": candidate["path"], "previous_sha256": candidate["previous_sha256"]}
    if candidate.get("deleted"):
        return {**item, "deleted": True}
    item.update({"content": candidate["content"]} if "content" in candidate
                else {"content_base64": candidate["content_base64"]})
    if "executable" in candidate:
        item["executable"] = candidate["executable"]
    return item


def acknowledge_published(workspace, previous_manifest, published_files, *, resolved_paths=()):
    """Advance CAS baselines only after the host has actually imported bytes.

    Host-owned SHA256 objects preserve exact three-way conflict bases.
    This does not commit, stage, revert or discard a native agent's other work.
    """
    root = _directory(workspace)
    entries = _entries(previous_manifest)
    seen, removed = set(), set()
    for item in published_files:
        name = _path(item.get("path"))
        if name in seen:
            raise NativeWorkspaceError("invalid_native_manifest")
        seen.add(name)
        path = _file(root, name)
        if item.get("deleted") is True and item.get("sha256") is None:
            # A published deletion: the baseline forgets the file only while
            # the private tree still agrees that it is gone.
            if path.exists() or path.is_symlink():
                raise NativeWorkspaceError("native_export_changed")
            entries.pop(name, None)
            removed.add(name)
            continue
        if not isinstance(item.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"]):
            raise NativeWorkspaceError("invalid_native_manifest")
        with path.open("rb") as stream:
            actual_sha = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual_sha != item["sha256"]:
            raise NativeWorkspaceError("native_export_changed")
        old = entries.get(name, {})
        executable = item["executable"] if "executable" in item else old.get("executable")
        entries[name] = {"path": name, "sha256": actual_sha, "bytes": path.stat().st_size,
            "text": item.get("text", True), "executable": executable}
        _remember_baseline(root, root, entries[name])
    resolved = {_path(name) for name in resolved_paths}
    for name in resolved:
        if name in removed:
            continue
        if name not in entries:
            raise NativeWorkspaceError("invalid_native_resolution")
        with _file(root, name).open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != entries[name]["sha256"]:
                raise NativeWorkspaceError("native_resolution_not_published")
    receipt = {**previous_manifest, "files": [entries[key] for key in sorted(entries)],
               "conflicts": [item for item in previous_manifest.get("conflicts", [])
                             if item["path"] not in seen | resolved]}
    _save_receipt(root, receipt)
    return receipt


def discard_paths(workspace, previous_manifest, paths):
    """Put named paths back to their last published bytes in this private tree.

    Used only for work the user withdrew: its unsubmitted bytes must never be
    collected later. A file the baseline does not know is removed. Returns the
    new receipt and the paths that actually changed.
    """
    root = _directory(workspace)
    entries = _entries(previous_manifest)
    discarded = []
    for name in sorted({_path(value) for value in paths}):
        path = _file(root, name)
        before = entries.get(name)
        if not path.exists():
            if before is None:
                continue
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        elif before is None and path.is_dir():
            continue  # A folder named as a write path was never collected.
        elif not path.is_file():
            raise NativeWorkspaceError("invalid_native_file")
        elif before is None:
            path.unlink()
            discarded.append(name)
            continue
        elif _file_digest(path) == before["sha256"] and (
                before.get("executable") is None or bool(path.stat().st_mode & 0o111) == before["executable"]):
            continue
        raw = _read_baseline(root, before)
        temporary = path.with_name(".beanest-discard-" + str(uuid4()))
        try:
            with temporary.open("xb") as output:
                output.write(raw)
            temporary.chmod(0o700 if before.get("executable") else 0o600)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        discarded.append(name)
    names = set(discarded) | {_path(value) for value in paths}
    receipt = {**previous_manifest, "conflicts": [item for item in previous_manifest.get("conflicts", [])
                                                   if item["path"] not in names]}
    _save_receipt(root, receipt)
    return receipt, discarded


def sync_workspace(workspace, previous_manifest, source_directory, source_manifest, *, cancelled=None,
                   merge=False, frozen=()):
    """Sync one exact shared revision without replacing unsubmitted local work.

    A file this tree changed and the shared revision changed too is a
    concurrent change. Without merge the tree keeps its bytes and a
    concurrent_changes conflict names the incoming and base versions. With
    merge it is merged as merge_shared merges it: changes at different places
    leave the merged text as this tree's change on top of the shared version,
    and changes to the same lines leave git's markers with the three versions
    kept under handoff. A path in frozen, a file already in conflict, and a
    binary file or a removal on either side are never merged.
    """
    root, source = _directory(workspace), _directory(source_directory)
    previous, incoming = _entries(previous_manifest), _entries(source_manifest)
    result = dict(previous)
    conflicts = {item["path"]: item for item in previous_manifest.get("conflicts", [])}
    context = _directory(root.parent / "handoff") / ("sync-" + str(uuid4()))
    # A conflict over a file the shared version dropped is in neither manifest any more;
    # it is still looked at, so that removing the private copy settles it.
    for name in sorted(set(previous) | set(incoming) | set(conflicts)):
        _cancelled(cancelled)
        before, wanted = previous.get(name), incoming.get(name)
        before_sha = before["sha256"] if before else None
        wanted_sha = wanted["sha256"] if wanted else None
        path = _file(root, name)
        if path.exists():
            with path.open("rb") as stream:
                local_sha = hashlib.file_digest(stream, "sha256").hexdigest()
        else:
            local_sha = None
        if local_sha == wanted_sha:
            if wanted:
                # Same bytes, but the shared version may have flipped the
                # executable bit. Take it unless this tree changed the mode.
                wanted_mode, before_mode = wanted.get("executable"), (before or {}).get("executable")
                local_mode = bool(path.stat().st_mode & 0o111)
                if wanted_mode is not None and local_mode != wanted_mode and (before_mode is None or local_mode == before_mode):
                    mode = path.stat().st_mode
                    path.chmod(mode | (mode & 0o444) >> 2 if wanted_mode else mode & ~0o111)
                _remember_baseline(root, source, wanted, cancelled)
                result[name] = dict(wanted)
            else:
                result.pop(name, None)
            if conflicts.get(name, {}).get("kind") == "concurrent_changes":
                conflicts.pop(name)
            continue
        if local_sha == before_sha:
            if wanted:
                _copy_verified(source, root, wanted, cancelled)
                _remember_baseline(root, source, wanted, cancelled)
                result[name] = dict(wanted)
            else:
                path.unlink(missing_ok=True)
                result.pop(name, None)
            continue
        if wanted_sha == before_sha:
            continue  # Preserve unpublished native bytes for the same owner.
        text = clean = None
        if merge and wanted and local_sha is not None and name not in conflicts and name not in frozen:
            raw_wanted = _file(source, name).read_bytes()
            if hashlib.sha256(raw_wanted).hexdigest() != wanted_sha:
                raise NativeWorkspaceError("native_export_changed")
            local = path.read_bytes()
            text, clean = merge_text(_read_baseline(root, before) if before else None, local, raw_wanted)
            if clean:
                _replace_private(path, text)
                _remember_baseline(root, source, wanted, cancelled)
                result[name] = dict(wanted)
                continue
        context.mkdir(mode=0o700, parents=True, exist_ok=True)
        conflict = {"kind": "concurrent_changes", "path": name, "baseline_sha256": before_sha,
                    "source_sha256": wanted_sha, "candidate_sha256": local_sha}
        if name in conflicts and conflicts[name].get("markers") and conflicts[name].get("candidate_sha256") == local_sha:
            # The file still holds the markers an earlier merge wrote: still nobody's version.
            conflict["markers"] = True
        if text is not None:
            yours = context / "yours" / name
            yours.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with yours.open("xb") as output:
                output.write(local)
            yours.chmod(0o600)
            conflict["yours_path"] = str(yours)
            _replace_private(path, text)
            conflict.update(candidate_sha256=hashlib.sha256(text).hexdigest(), markers=True)
        if wanted:
            export = context / "incoming"
            export.mkdir(mode=0o700, exist_ok=True)
            _copy_verified(source, export, wanted, cancelled)
            conflict["incoming_path"] = str(export / name)
        if before:
            raw = _read_baseline(root, before)
            target = context / "baseline" / name
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with target.open("xb") as output:
                output.write(raw)
            target.chmod(0o600)
            conflict["baseline_path"] = str(target)
        conflicts[name] = conflict
        # The local conflict is still unpublished, but any later host import
        # must compare against the incoming shared SHA, not the old baseline.
        if wanted:
            _remember_baseline(root, source, wanted, cancelled)
            result[name] = dict(wanted)
        else:
            result.pop(name, None)
    receipt = {**previous_manifest, "files": [result[key] for key in sorted(result)],
               "conflicts": [conflicts[key] for key in sorted(conflicts)],
               "synced_revision": source_manifest.get("revision"),
               "synced_index_sha256": source_manifest.get("index_sha256")}
    _save_receipt(root, receipt)
    return receipt


# What git writes around the two sides of a conflict, naming whose each side is.
MERGE_LABELS = ("your private copy", "base both started from", "shared copy (merged first)")


def _merge_text_form(raw):
    if raw is None:
        return None
    try:
        content = raw.decode("utf-8")
    except UnicodeError:
        return None
    return None if any(ord(char) < 32 and char not in "\r\n\t" for char in content) else content


def merge_text(base, ours, theirs, labels=MERGE_LABELS):
    """Three-way merge of exact bytes, the way `git merge-file` merges a file.

    Returns (merged bytes, clean). base None means neither side had the file
    before (both added it). Changes at different places merge cleanly; changes
    to the same lines give git's conflict markers with clean False. Only text
    merges: a binary side, or a side that removed the file, gives (None, False).
    """
    if ours is None or theirs is None or any(
            value is not None and _merge_text_form(value) is None for value in (base, ours, theirs)):
        return None, False
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    with tempfile.TemporaryDirectory(prefix="beanest-merge-") as folder:
        names = []
        for label, raw in (("ours", ours), ("base", base or b""), ("theirs", theirs)):
            target = Path(folder) / label
            target.write_bytes(raw)
            names.append(str(target))
        process = subprocess.run(["git", "merge-file", "-p", "-L", labels[0], "-L", labels[1],
                                  "-L", labels[2], *names], env=environment, capture_output=True, timeout=60)
    # The exit status is the number of conflicts; a failure is negative (255 here).
    if not 0 <= process.returncode < 128:
        raise NativeWorkspaceError("native_merge_failed")
    return process.stdout, process.returncode == 0


def _replace_private(path, raw):
    """Write raw over one private file in place, keeping its mode."""
    mode = path.stat().st_mode if path.exists() else 0o600
    temporary = path.with_name(".beanest-merge-" + str(uuid4()))
    try:
        with temporary.open("xb") as output:
            output.write(raw)
        temporary.chmod(stat.S_IMODE(mode))
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def merge_shared(workspace, previous_manifest, shared):
    """Merge the shared copy's newer version of some files into this private tree.

    Used when a partner's result lands after another result changed the same
    files: as git merges a branch, each file the shared copy changed since
    this tree's baseline is merged with this tree's own change. shared maps a
    path to None (the shared copy no longer has it) or to its shared entry
    {sha256, bytes, text, executable?} plus its exact "raw" bytes. Nothing
    else in the tree or its baseline changes.

    For each file the baseline moves to the shared version, so whatever this
    tree publishes next is a change on top of it. Then:
    - same bytes on both sides: nothing left to publish for it;
    - changes at different places: the merged text replaces the private file
      and is this tree's change to publish (merged);
    - changes to the same lines: the private file gets git's conflict markers
      (text) or keeps its own bytes (binary, or a removal on one side), and a
      concurrent_changes conflict names the three versions kept under handoff
      (conflicts). collect_changes refuses to publish the file until it changes.
    Returns (receipt, merged paths, conflict paths).
    """
    root = _directory(workspace)
    previous = _entries(previous_manifest)
    result = dict(previous)
    conflicts = {item["path"]: item for item in previous_manifest.get("conflicts", [])}
    context = _directory(root.parent / "handoff") / ("merge-" + str(uuid4()))
    merged, conflicted = [], []
    for name in sorted(shared):
        _path(name)
        wanted = shared[name]
        if wanted is not None:
            raw_wanted = wanted["raw"]
            if hashlib.sha256(raw_wanted).hexdigest() != wanted["sha256"] or len(raw_wanted) != wanted["bytes"]:
                raise NativeWorkspaceError("native_export_changed")
            wanted = {"path": name, "sha256": wanted["sha256"], "bytes": wanted["bytes"],
                      "text": bool(wanted.get("text", True)), "executable": wanted.get("executable")}
        before = previous.get(name)
        path = _file(root, name)
        local = path.read_bytes() if path.is_file() else None
        local_sha = hashlib.sha256(local).hexdigest() if local is not None else None
        wanted_sha = wanted["sha256"] if wanted else None
        if wanted is not None:
            # Keep the exact shared bytes as a baseline object, the way sync does.
            store = _baseline_store(root)
            if not (store / wanted_sha).exists():
                staging = store / ("merge-" + str(uuid4()))
                try:
                    with staging.open("xb") as output:
                        output.write(raw_wanted)
                    os.replace(staging, store / wanted_sha)
                finally:
                    staging.unlink(missing_ok=True)
            result[name] = wanted
        else:
            result.pop(name, None)
        if local_sha == wanted_sha:
            conflicts.pop(name, None)
            continue
        base = _read_baseline(root, before) if before else None
        text, clean = merge_text(base, local, raw_wanted if wanted is not None else None)
        if clean:
            _replace_private(path, text)
            conflicts.pop(name, None)
            merged.append(name)
            continue
        context.mkdir(mode=0o700, parents=True, exist_ok=True)
        conflict = {"kind": "concurrent_changes", "path": name,
                    "baseline_sha256": before["sha256"] if before else None,
                    "source_sha256": wanted_sha, "candidate_sha256": local_sha}
        for label, raw in (("incoming", raw_wanted if wanted is not None else None), ("baseline", base), ("yours", local)):
            if raw is None:
                continue
            target = context / label / name
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with target.open("xb") as output:
                output.write(raw)
            target.chmod(0o600)
            conflict[label + "_path"] = str(target)
        if text is not None:
            _replace_private(path, text)
            conflict.update(candidate_sha256=hashlib.sha256(text).hexdigest(), markers=True)
        conflicts[name] = conflict
        conflicted.append(name)
    receipt = {**previous_manifest, "files": [result[key] for key in sorted(result)],
               "conflicts": [conflicts[key] for key in sorted(conflicts)]}
    _save_receipt(root, receipt)
    return receipt, merged, conflicted
