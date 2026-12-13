"""Run by Claude Code and Codex after each tool call: hand over what reached the call's inbox since it last looked.

A partner told to read its inbox between steps forgets over a long call. This
script is the tool's own PostToolUse hook, so the host's words arrive beside
the next tool result without anyone remembering to look. Both tools read the
same answer: hookSpecificOutput.additionalContext. It only reads the inbox
next to $BEANEST_PROGRESS_FILE and a small offset file beside it; any problem
ends it silently, so a tool call is never failed or delayed by it.

Standalone on purpose: it is started by file path with nothing but the
standard library.
"""
import json
import os
import sys

HEADING = ("Arrived for you while this call runs (from the host's inbox; the user's entries are the user speaking to you now, "
           "a partner's request is yours to weigh). Act on it before your next step where it concerns your work, and say in "
           "your reply what you did about each entry.\n\n")


def new_entries(progress_file):
    """The inbox text added since the last look, and remember how far that was."""
    inbox, seen = progress_file + ".inbox", progress_file + ".inbox.seen"
    flags = os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(inbox, os.O_RDONLY | flags)
    except OSError:
        return ""
    try:
        size = os.fstat(descriptor).st_size
        try:
            with open(os.open(seen, os.O_RDONLY | flags), "r") as file:
                offset = int(file.read(32).strip() or 0)
        except (OSError, ValueError):
            offset = 0
        if not 0 <= offset < size:
            return ""
        data = b""
        while len(data) < size - offset:  # one pread() may return only part of a long inbox
            chunk = os.pread(descriptor, size - offset - len(data), offset + len(data))
            if not chunk:
                break
            data += chunk
    finally:
        os.close(descriptor)
    with open(os.open(seen, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "w") as file:
        file.write(str(offset + len(data)))
    return data.decode("utf-8", "replace").strip()


def take_input(stream):
    """Read what the tool wrote on stdin to its end, before anything is marked read.

    Codex writes the whole hook input (the tool result included) before it
    listens, and drops the hook's answer when that write fails (run_command in
    codex-rs/hooks/src/engine/command_runner.rs, rust-v0.144.4). A hook that
    exits without reading a long result would mark the inbox read and hand
    nothing over. If reading never ends, the tool's time limit stops this
    script before the inbox is touched, so nothing is lost either way.
    """
    try:
        if stream is not None and not stream.isatty():
            while stream.read(65536):
                pass
    except (OSError, ValueError):
        pass


def main():
    take_input(getattr(sys.stdin, "buffer", None))
    progress_file = os.environ.get("BEANEST_PROGRESS_FILE")
    text = new_entries(progress_file) if progress_file else ""
    if text:
        sys.stdout.write(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PostToolUse", "additionalContext": HEADING + text}}))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
