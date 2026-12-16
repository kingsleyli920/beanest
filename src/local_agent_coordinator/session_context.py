"""Where a partner CLI keeps a native session's own log, and what one call added to it.

Read from the partner CLI's own session file, only what the call appended.
A compaction replaces the session's history with a summary, so rules the host
sent earlier in that session are no longer there word for word. When a
session ends at a milestone, the next one is told where this file is, so what
the earlier session read, ran and decided stays readable.

Best effort and read-only: None means "not known", and callers then assume
the worst (the session may have compacted, its size is unknown).
"""
from __future__ import annotations

import json
import os
import re
import stat
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path


def mark(path):
    """(device, inode, size) of a session file now, or None when there is no regular file."""
    if path is None:
        return None
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    return (info.st_dev, info.st_ino, info.st_size) if stat.S_ISREG(info.st_mode) else None


def appended_lines(path, before):
    """Complete lines added to path since before (from the start when before is None).

    Returns None when the file was replaced or shrank since, or cannot be read.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            return None
        offset = 0
        if before is not None:
            if (info.st_dev, info.st_ino) != tuple(before[:2]) or info.st_size < before[2]:
                return None
            offset = before[2]
        stream.seek(offset)
        return [raw for raw in stream if raw.endswith(b"\n")]


def claude_session_file(home, cwd, session_id):
    """The transcript Claude Code keeps for one session: projects/<cwd, each other character a dash>/<id>.jsonl."""
    return Path(home) / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(cwd)) / (str(session_id) + ".jsonl")


def codex_rollout(home, session_id):
    """The rollout file Codex keeps for one thread, or None when it is not exactly one file.

    Codex names it rollout-<time>-<thread id>.jsonl under sessions/YYYY/MM/DD; the
    thread id is a UUIDv7, so its own timestamp gives the day (one either side
    covers time zones).
    """
    try:
        identifier = uuid.UUID(str(session_id))
    except (ValueError, TypeError, AttributeError):
        return None
    if identifier.version != 7:
        return None
    day = datetime.fromtimestamp((identifier.int >> 80) / 1000, timezone.utc).date()
    found = []
    for offset in (-1, 0, 1):
        folder = Path(home) / "sessions" / (day + timedelta(days=offset)).strftime("%Y/%m/%d")
        found += [path for path in folder.glob("rollout-*-" + str(identifier) + ".jsonl") if not path.is_symlink()]
    return found[0] if len(found) == 1 else None


def codex_turn(path, before):
    """{"compacted", "context_tokens"} for what one Codex call appended to its rollout, or None.

    A "compacted" record is Codex replacing the history with its summary.
    Each model request writes a token_count event whose last_token_usage is
    that request alone; the last one's input and output are what the session
    carries into its next call.
    """
    lines = appended_lines(path, before) if path is not None else None
    if lines is None:
        return None
    compacted, last = False, None
    for raw in lines:
        if b"compact" not in raw and b"token_count" not in raw:
            continue
        try:
            row = json.loads(raw)
        except (ValueError, UnicodeDecodeError, RecursionError):
            return None
        if not isinstance(row, dict):
            continue
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        if row.get("type") == "compacted" or (row.get("type") == "event_msg"
                                              and payload.get("type") in {"compacted", "context_compacted"}):
            compacted = True
        elif row.get("type") == "event_msg" and payload.get("type") == "token_count":
            info = payload.get("info")
            usage = info.get("last_token_usage") if isinstance(info, dict) else None
            if isinstance(usage, dict) and type(usage.get("input_tokens")) is int and usage["input_tokens"] >= 0:
                last = usage
    tokens = None
    if last is not None:
        output = last.get("output_tokens")
        tokens = last["input_tokens"] + (output if type(output) is int and output >= 0 else 0)
    return {"compacted": compacted, "context_tokens": tokens}
