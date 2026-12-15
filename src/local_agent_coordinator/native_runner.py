"""Keeps one native CLI call going when the service that started it stops.

native_adapters starts this for every Claude Code and Codex call, in a session
of its own, with the call's directory. It starts the CLI in a further session
of its own (so the CLI's process group is the one cleanup ends, as before),
with the prompt as its input and its output going to a file in that directory,
and writes down how the CLI ended. Nothing here needs the service: a service
that stops (an upgrade, a quit, a crash) leaves the call running, and the next
one reads the same files and carries on.

Files in the call directory:
  stdin        the prompt; opened for the CLI and removed at once
  output       what the CLI writes, whole
  lease        touched by the service while it follows the call
  started.json this process and the CLI: PID and start time as ps prints it
  owned.json   processes of the call seen while no service followed it
  exit.json    the CLI's exit status, and why it ended if this process ended it

An abandoned call does not run for ever: once no service has touched the lease
for the unclaimed limit, or the call's own deadline passes, this ends the CLI
and everything it started that it saw. Time asleep does not count toward the
unclaimed limit. A call whose directory is gone can never be followed, so it
is ended at once; and whatever else goes wrong here, the CLI is ended rather
than left running with nobody to end it.

Standard library only, all imported here at the start: an upgrade replaces the
application, this file and the interpreter's files with it, while a call it
started is still running.

Usage: python -I -B native_runner.py DIRECTORY DEADLINE UNCLAIMED_SECONDS -- ARGV...
DEADLINE is an epoch time, or '-' for none.
"""
import json
import os
import signal
import subprocess
import sys
import threading
import time

VERSION = 1
POLL_SECONDS = 0.05
# The service touches the lease every second. Unchanged for this long, nobody
# is following the call, and this process watches what the CLI starts instead.
AWAY_SECONDS = 3.0
TRACK_EVERY_SECONDS = 2.0
TERM_GRACE_SECONDS = 5.0
# How much of the CLI's stderr a failed call's record keeps, and how large the file may grow.
SAID_BYTES = 2000
STDERR_BYTES = 8 * 1024 * 1024


def _write(directory, name, value):
    temporary = os.path.join(directory, '.' + name + '.tmp')
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w') as file:
        json.dump(value, file)
        file.flush()
        os.fsync(file.fileno())
    os.replace(temporary, os.path.join(directory, name))


def _save(directory, name, value):
    """_write, reporting failure instead of raising (a directory removed under the call)."""
    try:
        _write(directory, name, value)
        return True
    except OSError:
        return False


def _said(directory):
    """The end of what the CLI wrote to stderr, or '' (nothing written, or the file is gone)."""
    try:
        with open(os.path.join(directory, 'stderr'), 'rb') as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - SAID_BYTES))
            return stream.read().decode('utf-8', 'replace').strip()
    except OSError:
        return ''


def _bound_stderr(directory):
    """A CLI that logs to stderr for hours must not fill the disk: past the limit the file starts over."""
    path = os.path.join(directory, 'stderr')
    try:
        if os.stat(path).st_size > STDERR_BYTES:
            os.truncate(path, 0)
    except OSError:
        pass


def _table():
    """pid -> (ppid, pgid, start time, state), the way native_adapters._processes reads it; {} if unknown."""
    try:
        completed = subprocess.run(['ps', '-axo', 'pid=,ppid=,pgid=,lstart=,stat='], capture_output=True,
                                   timeout=10, check=False, env={'LC_ALL': 'C', 'PATH': '/usr/bin:/bin'})
    except (OSError, subprocess.SubprocessError):
        return {}
    if completed.returncode:
        return {}
    result = {}
    for line in completed.stdout.decode('utf-8', 'replace').splitlines():
        parts = line.split()
        if len(parts) >= 9:
            try:
                result[int(parts[0])] = (int(parts[1]), int(parts[2]), ' '.join(parts[3:8]), parts[8])
            except ValueError:
                continue
    return result


def _identity(table, pid):
    row = table.get(pid)
    return {'pid': pid, 'started': row[2] if row is not None else None}


def _track(cli, owned, table):
    """Add the CLI's group and the children of processes already seen; True if anything was added."""
    added, changed = False, True
    while changed:
        changed = False
        for pid, (parent, group, started, _state) in table.items():
            if pid == os.getpid() or owned.get(pid) == started:
                continue
            live_parent = parent in owned and parent in table and table[parent][2] == owned[parent]
            if pid == cli or group == cli or live_parent:
                owned[pid] = started
                added = changed = True
    return added


def _signal_owned(cli, owned, sig, group=True):
    """Signal the CLI's group (while the CLI is unreaped its PID is not reused) and what was seen of the call."""
    if group:
        try:
            os.killpg(cli, sig)
        except OSError:
            pass
    table = _table()
    for pid, started in owned.items():
        row = table.get(pid)
        if pid != os.getpid() and row is not None and row[2] == started and 'Z' not in row[3]:
            try:
                os.kill(pid, sig)
            except OSError:
                pass


def main(argv):
    if len(argv) < 6 or argv[4] != '--':
        return 2
    directory, deadline, unclaimed, command = argv[1], argv[2], float(argv[3]), argv[5:]
    deadline = None if deadline == '-' else float(deadline)
    # A handler, not SIG_IGN: an ignored signal would stay ignored in the CLI.
    terminate = threading.Event()
    signal.signal(signal.SIGTERM, lambda _signum, _frame: terminate.set())
    stdin = os.open(os.path.join(directory, 'stdin'), os.O_RDONLY | os.O_NOFOLLOW)
    os.unlink(os.path.join(directory, 'stdin'))
    output = os.open(os.path.join(directory, 'output'),
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    # What the CLI says when it refuses a call ("Input exceeds the maximum length") goes to stderr only.
    # Thrown away, a real room's calls ended in seconds for hours with nothing to say why.
    errors = os.open(os.path.join(directory, 'stderr'),
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        # restore_signals: the SIGPIPE Python ignores here is the default again in the CLI.
        child = subprocess.Popen(command, stdin=stdin, stdout=output, stderr=errors,
                                 start_new_session=True, close_fds=True, restore_signals=True)
    except OSError:
        table = _table()
        _write(directory, 'started.json', {'version': VERSION, 'runner': _identity(table, os.getpid()),
                                           'cli': None, 'error': 'spawn_failed'})
        _write(directory, 'exit.json', {'version': VERSION, 'returncode': None, 'ended': 'spawn_failed'})
        return 0
    finally:
        os.close(stdin)
        os.close(output)
        os.close(errors)
    finished, status = threading.Event(), {}

    def wait():
        status['code'] = child.wait()
        finished.set()

    threading.Thread(target=wait, daemon=True).start()
    owned = {}
    try:
        return _follow(directory, deadline, unclaimed, child, finished, status, terminate, owned)
    except BaseException:
        # Whatever went wrong here, the CLI is not left running without its runner.
        _end(child.pid, owned, finished)
        raise


def _end(cli, owned, finished):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        _signal_owned(cli, owned, sig, group=not finished.is_set())
        finished.wait(TERM_GRACE_SECONDS)
    finished.wait()


def _follow(directory, deadline, unclaimed, child, finished, status, terminate, owned):
    table = _table()
    started = _save(directory, 'started.json', {'version': VERSION, 'runner': _identity(table, os.getpid()),
                                                'cli': _identity(table, child.pid)})
    lease = os.path.join(directory, 'lease')

    def touched():
        try:
            return os.stat(lease).st_mtime_ns
        except OSError:
            return None

    seen, changed_at, tracked_at = touched(), time.monotonic(), None
    ended = None if started else 'directory_gone'
    while ended is None and not finished.wait(POLL_SECONDS):
        now = time.monotonic()
        current = touched()
        if current != seen:
            seen, changed_at = current, now
        if terminate.is_set():
            ended = 'terminated'
        elif current is None and not os.path.isdir(directory):
            # No record is left to follow the call by.
            ended = 'directory_gone'
        elif deadline is not None and time.time() >= deadline:
            ended = 'deadline'
        elif now - changed_at >= unclaimed:
            ended = 'unclaimed'
        if ended is not None:
            break
        _bound_stderr(directory)
        if now - changed_at >= AWAY_SECONDS and (tracked_at is None or now - tracked_at >= TRACK_EVERY_SECONDS):
            tracked_at = now
            if _track(child.pid, owned, _table()):
                _save(directory, 'owned.json', {'version': VERSION, 'processes': owned})
    if ended is not None:
        _track(child.pid, owned, _table())
        _save(directory, 'owned.json', {'version': VERSION, 'processes': owned})
        _end(child.pid, owned, finished)
    _save(directory, 'exit.json', {'version': VERSION, 'returncode': status['code'], 'ended': ended,
                                   **({'said': said} if status['code'] and (said := _said(directory)) else {})})
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
