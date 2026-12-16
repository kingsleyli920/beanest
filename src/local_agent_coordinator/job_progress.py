"""Files that sit beside one native call, outside every project tree.

The progress file is written by whatever the partner's command chooses to
write, so its content is untrusted display text. It is never tool activity,
progress evidence, model context or proof that anything succeeded; see
docs/room-contract.md. The inbox carries what reaches the call while it runs,
and the context file the call's complete context, for the partner to look up.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat
import unicodedata
import uuid

ENVIRONMENT_VARIABLE = "BEANEST_PROGRESS_FILE"
MAX_READ_BYTES = 4096
MAX_CHARACTERS = 200
MIN_EVENT_SECONDS = 30

_TERMINAL_SEQUENCE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b[@-Z\\-_]")
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def create_progress_file(directory):
    """Create an empty private file and return its absolute path."""
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise ValueError("progress directory must be private")
    path = directory.resolve() / f"{uuid.uuid4()}.progress"
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
    return path


def remove_progress_file(path):
    """Delete the file and its inbox; the command may already have removed or replaced either."""
    for name in (path, inbox_path(path), str(inbox_path(path)) + ".seen"):
        try:
            os.unlink(name)
        except OSError:
            pass


# A call's complete context, which its prompt sends only in part. Real rooms sent
# 400,000 to 800,000 characters of board and history in every call, and the
# partner's resumed session compacted after nearly each one, losing its own work.
# Each call gets a directory of its own, so a CLI that must be let into a
# directory to read a file there (Claude Code's --add-dir) is let into nothing else.
CONTEXT_ENVIRONMENT_VARIABLE = "BEANEST_CONTEXT_FILE"
CONTEXT_FILE_NAME = "context.json"
_CALL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def _private_directory(directory):
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
        raise ValueError("context directory must be private")


def write_context_file(root, call_id, text):
    """Write root/<call_id>/context.json whole (0600, directory 0700) and return its absolute path.

    A temporary file is renamed over the old one, so a reader sees the earlier
    file or the new one, never part of it.
    """
    if not isinstance(call_id, str) or not _CALL_NAME.fullmatch(call_id):
        raise ValueError("invalid call id")
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private_directory(root)
    directory = root.resolve() / call_id
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        pass
    _private_directory(directory)
    temporary = directory / f".{uuid.uuid4()}.tmp"
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(text)
        os.replace(temporary, directory / CONTEXT_FILE_NAME)
    finally:
        try:
            os.unlink(temporary)
        except OSError:
            pass
    return directory / CONTEXT_FILE_NAME


def remove_context_file(root, call_id):
    """Delete a call's context directory and what is in it; it may already be gone."""
    if not isinstance(call_id, str) or not _CALL_NAME.fullmatch(call_id):
        return
    directory = Path(root) / call_id
    try:
        _private_directory(directory)
        names = os.listdir(directory)
    except (OSError, ValueError):
        return
    for name in names:
        try:
            os.unlink(directory / name)
        except OSError:
            pass
    try:
        os.rmdir(directory)
    except OSError:
        pass


def sweep_context_files(root, keep=()):
    """Delete every call's context directory except those named in keep (calls still running)."""
    try:
        names = os.listdir(root)
    except OSError:
        return
    for name in names:
        if name not in keep:
            remove_context_file(root, name)


# The other direction: what reaches a partner while its call is running. The
# host appends, the partner reads between steps. It sits beside the progress
# file, so every tool that can reach one can reach the other.
INBOX_SUFFIX = ".inbox"


def inbox_path(progress_path):
    return Path(str(progress_path) + INBOX_SUFFIX)


def append_inbox(progress_path, heading, text):
    """Append one whole entry for the running call to read; False when it could not be written.

    The entry is never cut: the call marks what it read as delivered, so a cut
    would drop the rest of the user's words without anyone knowing.
    """
    entry = f"## {_display_text(heading)}\n{text.strip()}\n\n"
    try:
        descriptor = os.open(inbox_path(progress_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    except OSError:
        return False
    try:
        data = entry.encode("utf-8")
        while data:  # one write() may take only part of a long entry
            data = data[os.write(descriptor, data):]
        return True
    except OSError:
        return False
    finally:
        os.close(descriptor)


def _display_text(line):
    without_sequences = _TERMINAL_SEQUENCE.sub("", line).replace("\t", " ")
    return "".join(character for character in without_sequences
                   if unicodedata.category(character) not in {"Cc", "Cf"}).strip()


def read_progress_line(path, *, redact=lambda text: text):
    """Return the last displayable line from the end of the file, or None.

    Anything that is not a plain readable file yields None: a missing file, a
    symlink, or a FIFO opened by a command (O_NONBLOCK keeps that from hanging).
    Redaction runs before the length cap so a cut cannot expose half a secret.
    """
    try:
        descriptor = os.open(path, _READ_FLAGS)
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            return None
        start = max(0, info.st_size - MAX_READ_BYTES)
        data = os.pread(descriptor, MAX_READ_BYTES, start)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if start:
        # The window can open in the middle of a character; that half is ours.
        data = data[next((index for index, byte in enumerate(data) if byte & 0xC0 != 0x80), len(data)):]
    for line in reversed(data.decode("utf-8", "replace").splitlines()):
        text = _display_text(line)
        if text:
            return redact(text)[:MAX_CHARACTERS]
    return None


class ProgressThrottle:
    """Decide whether a read line deserves a new event for this job."""

    def __init__(self, minimum_seconds=MIN_EVENT_SECONDS):
        self.minimum_seconds = minimum_seconds
        self.text = None
        self.recorded_at = None

    def due(self, text, now):
        if not text or text == self.text:
            return False
        # A clock stepped backwards must not silence the channel.
        return self.recorded_at is None or not 0 <= now - self.recorded_at < self.minimum_seconds

    def mark(self, text, now):
        self.text, self.recorded_at = text, now
