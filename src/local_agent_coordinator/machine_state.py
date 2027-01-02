"""What this computer has left while partners' calls run: free disk, load, and whose processes are heavy.

Partners share one machine and each plans its own work. A process pool sized to
every core, or frames written to a temporary folder by the gigabyte, is a fine
choice for one call alone and a bad one beside three others: a real machine froze
on 2027-01-01 with two all-core pools at once, a load of 189 on 14 cores and
11 GB of disk left, and was restarted by its power button. The host limits no
one. It tells each call what the machine looks like when the call starts, and
again when the disk or the processor gets tight, and the partners decide.

Only the standard library and ps; every reading that fails is left out rather
than guessed.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

GB = 1024 ** 3
HEAVY_CPU_PERCENT = 50.0  # of one core
HEAVY_MEMORY_MB = 1024
LISTED = 4  # heavy commands named per call, and other programs

# When a call hears about the machine while it runs (Watch).
DISK_LOW_GB = 30.0
DISK_CRITICAL_GB = 15.0
DISK_FALLING_GB = 10.0  # this much less free space within DISK_FALLING_SECONDS, while under DISK_FALLING_BELOW_GB
DISK_FALLING_SECONDS = 15 * 60
DISK_FALLING_BELOW_GB = 60.0
LOAD_NOW_PER_CORE = 3.0  # load over the last minute, per core
LOAD_HELD_PER_CORE = 2.0  # and over five minutes: a short spike is no news
REPEAT_SECONDS = 30 * 60


def process_table():
    """pid -> (parent pid, CPU percent of one core, resident MB, command name); {} when ps cannot be read."""
    try:
        completed = subprocess.run(["ps", "-axo", "pid=,ppid=,%cpu=,rss=,comm="], capture_output=True, timeout=10,
                                   check=False, env={"PATH": "/bin:/usr/bin", "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return {}
    if completed.returncode:
        return {}
    table = {}
    for line in completed.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        try:
            pid, parent, cpu, resident = int(parts[0]), int(parts[1]), float(parts[2]), int(parts[3])
        except ValueError:
            continue
        table[pid] = (parent, cpu, resident / 1024, os.path.basename(parts[4].strip()) or parts[4].strip())
    return table


def memory_pressure():
    """'normal', 'warning' or 'critical' as macOS reports it; None elsewhere or when it cannot be read."""
    if sys.platform != "darwin":
        return None
    try:
        completed = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"], capture_output=True,
                                   timeout=5, check=False, env={"PATH": "/bin:/usr/bin:/usr/sbin", "LC_ALL": "C"})
        level = int(completed.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return {1: "normal", 2: "warning", 4: "critical"}.get(level)


def disks(paths):
    """Free and total space of each disk that holds one of paths ({label: path}), one entry per disk."""
    seen = {}
    for label, path in paths.items():
        try:
            device = os.stat(path).st_dev
            info = os.statvfs(path)
        except OSError:
            continue
        if device not in seen:
            seen[device] = {"free_gb": round(info.f_bavail * info.f_frsize / GB, 1),
                            "size_gb": round(info.f_blocks * info.f_frsize / GB, 1), "holds": []}
        seen[device]["holds"].append(label)
    return list(seen.values())


def _usage(pids, table, *, heavy_only=False):
    """What these processes use, and the heaviest commands among them (one entry per command name)."""
    groups = {}
    for pid in pids:
        _parent, cpu, memory, command = table[pid]
        group = groups.setdefault(command, {"command": command, "count": 0, "cpu_percent": 0.0, "memory_mb": 0.0})
        group["count"] += 1
        group["cpu_percent"] += cpu
        group["memory_mb"] += memory
    heavy = sorted((group for group in groups.values()
                    if group["cpu_percent"] >= HEAVY_CPU_PERCENT or group["memory_mb"] >= HEAVY_MEMORY_MB),
                   key=lambda group: (-group["cpu_percent"], -group["memory_mb"]))[:LISTED]
    heavy = [{**group, "cpu_percent": round(group["cpu_percent"]), "memory_mb": round(group["memory_mb"])} for group in heavy]
    if heavy_only:
        return heavy
    return {"processes": len(pids), "cpu_percent": round(sum(table[pid][1] for pid in pids)),
            "memory_mb": round(sum(table[pid][2] for pid in pids)), "heavy": heavy}


def sample(paths, roots, *, table=None, pressure=None, load=None, cores=None):
    """The machine now. roots: {call: the process its CLI runs as}; each call is that process and all below it.

    A process below no call's CLI (the user's own programs, a partner's
    command that left its call's tree) counts as another program.
    """
    table = process_table() if table is None else table
    children = {}
    for pid, row in table.items():
        children.setdefault(row[0], []).append(pid)
    owner = {}
    for call, root in roots.items():
        stack = [root] if root in table else []
        while stack:
            pid = stack.pop()
            if pid in owner:
                continue
            owner[pid] = call
            stack.extend(children.get(pid, ()))
    calls = {call: _usage([pid for pid, held in owner.items() if held == call], table) for call in roots}
    try:
        load = tuple(round(value, 1) for value in (os.getloadavg() if load is None else load))
    except OSError:
        load = None
    return {"cores": cores or os.cpu_count(), "load_average": list(load) if load else None,
            "memory_pressure": memory_pressure() if pressure is None else pressure, "disk": disks(paths),
            "calls": calls, "other_programs": _usage([pid for pid in table if pid not in owner], table, heavy_only=True)}


def _about(meta, room_id):
    """How one call is named to another: its session, whose room, its task or phase."""
    where = "this room" if meta.get("room") == room_id else "another room"
    doing = f"task {meta['task_id']}" if meta.get("task_id") else (meta.get("phase") or "a call")
    return {"session": meta.get("provider"), "room": where, "doing": doing}


def start_view(snapshot, calls, room_id, exclude=None):
    """context.machine for a call about to start: the machine and everything already running on it."""
    others = []
    for call, usage in snapshot["calls"].items():
        if call != exclude and call in calls and (usage["processes"] or usage["heavy"]):
            others.append({**_about(calls[call], room_id), "cpu_percent": usage["cpu_percent"],
                           "memory_mb": usage["memory_mb"], "heavy": usage["heavy"]})
    others.sort(key=lambda item: -item["cpu_percent"])
    return {"cores": snapshot["cores"], "load_average": snapshot["load_average"],
            "memory_pressure": snapshot["memory_pressure"], "disk": snapshot["disk"],
            "other_calls": others, "other_programs": snapshot["other_programs"]}


class Watch:
    """Which running calls are to hear about the machine now, and about what.

    A call hears of a condition once, again when it gets worse, and again
    every REPEAT_SECONDS while it lasts; a call that has ended is forgotten.
    """

    def __init__(self, clock):
        self.clock = clock
        self._free = []  # (time, least free GB of any disk), the last DISK_FALLING_SECONDS
        self._told = {}  # (call, kind) -> (level, time)

    def levels(self, snapshot):
        """{'disk': 1 low or falling fast, 2 nearly full; 'load': 1; 'memory': 1} for what is tight now."""
        now, levels = self.clock(), {}
        free = min((disk["free_gb"] for disk in snapshot["disk"]), default=None)
        if free is not None:
            self._free = [(when, gb) for when, gb in self._free if now - when <= DISK_FALLING_SECONDS] + [(now, free)]
            fallen = max(gb for _when, gb in self._free) - free
            if free < DISK_CRITICAL_GB:
                levels["disk"] = 2
            elif free < DISK_LOW_GB or free < DISK_FALLING_BELOW_GB and fallen >= DISK_FALLING_GB:
                levels["disk"] = 1
        load, cores = snapshot["load_average"], snapshot["cores"]
        if load and cores and load[0] >= LOAD_NOW_PER_CORE * cores and load[1] >= LOAD_HELD_PER_CORE * cores:
            levels["load"] = 1
        if snapshot["memory_pressure"] == "critical":
            levels["memory"] = 1
        return levels

    def earlier_free(self):
        """(seconds ago, GB) of the most free space seen lately, for 'it was X GB N minutes ago'."""
        if not self._free:
            return None
        now = self.clock()
        when, gb = max(self._free, key=lambda item: item[1])
        return now - when, gb

    def due(self, levels, calls):
        """{call: [kinds]} of the calls that have not yet heard about what is tight now."""
        now, due = self.clock(), {}
        for call in calls:
            kinds = [kind for kind, level in levels.items()
                     if (told := self._told.get((call, kind))) is None or level > told[0] or now - told[1] >= REPEAT_SECONDS]
            if kinds:
                due[call] = kinds
        return due

    def told(self, call, kinds, levels):
        now = self.clock()
        for kind in kinds:
            self._told[(call, kind)] = (levels[kind], now)

    def forget(self, call):
        for key in [key for key in self._told if key[0] == call]:
            del self._told[key]


_HEADINGS = {("disk", 1): "free disk space is low", ("disk", 2): "the disk is nearly full",
             ("load", 1): "this computer is overloaded", ("memory", 1): "memory is nearly full"}


def _gb(value):
    return f"{value:.1f} GB" if value < 100 else f"{value:.0f} GB"


def _memory(mb):
    return f"{mb / 1024:.1f} GB" if mb >= 1024 else f"{mb:.0f} MB"


def _heavy(groups):
    return ", ".join(f"{group['count']} × {group['command']} at {group['cpu_percent']}% CPU and {_memory(group['memory_mb'])}"
                     for group in groups)


def notice(snapshot, kinds, levels, call, calls, room_id, earlier=None):
    """(heading, text) of the note a running call gets in its inbox."""
    heading = "Machine: " + "; ".join(_HEADINGS[(kind, levels[kind])] for kind in kinds)
    lines = []
    for disk in snapshot["disk"]:
        line = f"Free disk space: {_gb(disk['free_gb'])} of {_gb(disk['size_gb'])} (holds {', '.join(disk['holds'])})"
        if earlier is not None and earlier[1] - disk["free_gb"] >= 1 and len(snapshot["disk"]) == 1:
            line += f", {_gb(earlier[1])} {max(1, round(earlier[0] / 60))} minutes ago"
        lines.append(line + ".")
    if snapshot["load_average"]:
        load = snapshot["load_average"]
        lines.append(f"Load: {load[0]:g} over the last minute, {load[1]:g} over five, on {snapshot['cores']} cores."
                     + (f" Memory pressure: {snapshot['memory_pressure']}." if snapshot["memory_pressure"] else ""))
    mine = snapshot["calls"].get(call)
    if mine is not None:
        lines.append(f"Your call: {mine['processes']} processes, {mine['cpu_percent']}% CPU, {_memory(mine['memory_mb'])}"
                     + (f", mostly {_heavy(mine['heavy'])}." if mine["heavy"] else "."))
    others = start_view(snapshot, calls, room_id, exclude=call)
    if others["other_calls"]:
        lines.append("Other calls: " + "; ".join(
            f"{item['session']}, {item['room']}, {item['doing']}: {item['cpu_percent']}% CPU, {_memory(item['memory_mb'])}"
            + (f", mostly {_heavy(item['heavy'])}" if item["heavy"] else "") for item in others["other_calls"]) + ".")
    if others["other_programs"]:
        lines.append("Other programs: " + _heavy(others["other_programs"]) + ".")
    advice = ["Nothing is stopped or slowed for you; how you go on is yours to decide."]
    if "disk" in kinds:
        advice.append("Delete large temporary files of yours (frames, renders, caches) that you no longer need, and do not "
                      "start work that writes many gigabytes until there is room.")
    if "load" in kinds or "memory" in kinds:
        advice.append("If your processes are among the heavy ones, fewer workers would leave room for the others.")
    return heading, "\n".join(lines + [" ".join(advice)])


def call_paths(workspace):
    """The places whose disk matters to every call: the partners' workspaces and the system temporary folder."""
    import tempfile
    return {"partner workspaces": str(Path(workspace).parent), "temporary files": tempfile.gettempdir()}
