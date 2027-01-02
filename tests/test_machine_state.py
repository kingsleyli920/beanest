"""Partners hear what the machine has left: in their call's context at the start, and in their inbox when it gets tight.

Real processes and ps for whose processes are whose; a fictional project, real
SQLite and the real job loop for the calls (see test_task_pool). Only the
machine's numbers are made up where a case needs a full disk or a load of 200.
"""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from local_agent_coordinator import job_progress, machine_state, native_adapters, room_prompts, room_service
import test_task_pool as pool

plan = pool.plan


def machine(free_gb=200.0, load=(2.0, 2.0, 2.0), pressure="normal", calls=None, others=None):
    return {"cores": 14, "load_average": list(load), "memory_pressure": pressure,
            "disk": [{"free_gb": free_gb, "size_gb": 926.4, "holds": ["partner workspaces", "temporary files"]}],
            "calls": calls or {}, "other_programs": others or []}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Sampling(unittest.TestCase):
    def test_a_call_is_its_cli_and_everything_below_it_and_the_rest_are_other_programs(self):
        # Catches a partner's pool (the CLI's grandchildren) missing from its call, or another
        # program counted as that call's.
        root = subprocess.Popen([sys.executable, "-c", "import subprocess, sys, time; "
                                 "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); time.sleep(60)"])
        stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        def end():
            subprocess.run(["pkill", "-P", str(root.pid)], check=False)
            for process in (root, stranger):
                process.kill()
                process.wait()
        self.addCleanup(end)
        for _ in range(100):
            table = machine_state.process_table()
            if sum(1 for row in table.values() if row[0] == root.pid):
                break
            time.sleep(0.05)
        snapshot = machine_state.sample({"here": tempfile.gettempdir()}, {"J1": root.pid, "gone": 999999999}, table=table)
        self.assertEqual(snapshot["calls"]["J1"]["processes"], 2)
        self.assertEqual(snapshot["calls"]["gone"], {"processes": 0, "cpu_percent": 0, "memory_mb": 0, "heavy": []})
        self.assertIn(stranger.pid, table)
        self.assertEqual(snapshot["cores"], os.cpu_count())
        self.assertEqual(len(snapshot["load_average"]), 3)
        self.assertEqual(snapshot["disk"][0]["holds"], ["here"])
        self.assertGreater(snapshot["disk"][0]["size_gb"], 0)

    def test_heavy_commands_are_summed_per_call_and_light_ones_are_left_out(self):
        # Catches nine pool workers shown as nine lines or not at all, and a shell at 0.1% named as heavy.
        table = {100: (1, 0.5, 300, "claude"), **{pid: (100, 90.0, 1024, "Python") for pid in range(101, 110)},
                 200: (1, 1.0, 200, "codex"), 201: (200, 30.0, 200, "ffmpeg"),
                 300: (1, 150.0, 4096, "Xcode"), 301: (1, 0.1, 5, "bash"), 302: (1, 10.0, 2048, "Chrome")}
        snapshot = machine_state.sample({}, {"J1": 100, "J2": 200}, table=table, pressure="normal", load=(3, 2, 1), cores=14)
        self.assertEqual(snapshot["calls"]["J1"], {"processes": 10, "cpu_percent": 810, "memory_mb": 9516, "heavy": [
            {"command": "Python", "count": 9, "cpu_percent": 810, "memory_mb": 9216}]})
        self.assertEqual(snapshot["calls"]["J2"], {"processes": 2, "cpu_percent": 31, "memory_mb": 400, "heavy": []})
        self.assertEqual(snapshot["other_programs"], [{"command": "Xcode", "count": 1, "cpu_percent": 150, "memory_mb": 4096},
                                                      {"command": "Chrome", "count": 1, "cpu_percent": 10, "memory_mb": 2048}])
        self.assertEqual(snapshot["load_average"], [3, 2, 1])

    def test_the_pid_of_a_recorded_call_is_read_from_its_launch_record(self):
        # Catches a call followed again after a restart never counted as anyone's.
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(native_adapters.call_cli_pid(directory))
            record = Path(directory) / "launch.json"
            record.write_text(json.dumps({"version": native_adapters.NATIVE_CALL_VERSION,
                                          "cli": {"pid": 4321, "started": "Thu Jan  1 17:50:00 2027"}}))
            self.assertEqual(native_adapters.call_cli_pid(directory), 4321)
            record.write_text(json.dumps({"version": native_adapters.NATIVE_CALL_VERSION, "cli": {"pid": "4321"}}))
            self.assertIsNone(native_adapters.call_cli_pid(directory))


class Watching(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.watch = machine_state.Watch(self.clock)

    def test_what_counts_as_tight(self):
        # Catches a warning at 200 GB free, none at 14 GB, and a one-minute spike of load taken for an overload.
        self.assertEqual(self.watch.levels(machine(free_gb=31)), {})
        self.assertEqual(self.watch.levels(machine(free_gb=29)), {"disk": 1})
        self.assertEqual(self.watch.levels(machine(free_gb=14)), {"disk": 2})
        self.assertEqual(self.watch.levels(machine(load=(45, 30, 10))), {"load": 1})
        self.assertEqual(self.watch.levels(machine(load=(45, 20, 10))), {})
        self.assertEqual(self.watch.levels(machine(load=(30, 30, 30))), {})
        self.assertEqual(self.watch.levels(machine(pressure="critical")), {"memory": 1})
        self.assertEqual(self.watch.levels(machine(pressure="warning")), {})

    def test_space_falling_fast_counts_only_when_little_is_left(self):
        # Catches a partner writing 10 GB of frames unannounced until 30 GB are left, and noise at 200 GB.
        self.assertEqual(self.watch.levels(machine(free_gb=200)), {})
        self.clock.now += 300
        self.assertEqual(self.watch.levels(machine(free_gb=150)), {}, "50 GB gone, but 150 GB left")
        self.clock.now += 16 * 60
        self.assertEqual(self.watch.levels(machine(free_gb=65)), {}, "the earlier looks are more than 15 minutes old")
        self.clock.now += 300
        self.assertEqual(self.watch.levels(machine(free_gb=59)), {}, "6 GB in five minutes")
        self.clock.now += 300
        self.assertEqual(self.watch.levels(machine(free_gb=48)), {"disk": 1})
        self.assertEqual(self.watch.earlier_free(), (600, 65))
        self.clock.now += 16 * 60
        self.assertEqual(self.watch.levels(machine(free_gb=47)), {}, "a fall longer ago is no longer news")

    def test_a_call_hears_once_again_when_worse_and_again_after_half_an_hour(self):
        # Catches a note after every look (every minute) and a nearly full disk not told because low was.
        levels = {"disk": 1, "load": 1}
        self.assertEqual(self.watch.due(levels, ["J1", "J2"]), {"J1": ["disk", "load"], "J2": ["disk", "load"]})
        self.watch.told("J1", ["disk", "load"], levels)
        self.assertEqual(self.watch.due(levels, ["J1", "J2"]), {"J2": ["disk", "load"]})
        self.assertEqual(self.watch.due({"disk": 2, "load": 1}, ["J1"]), {"J1": ["disk"]})
        self.clock.now += machine_state.REPEAT_SECONDS
        self.assertEqual(self.watch.due(levels, ["J1"]), {"J1": ["disk", "load"]})
        self.watch.told("J1", ["disk", "load"], levels)
        self.watch.forget("J1")
        self.assertEqual(self.watch.due(levels, ["J1"]), {"J1": ["disk", "load"]})

    def test_the_note_says_what_is_whose_and_leaves_the_choice_to_the_partner(self):
        # Catches a note that names no culprit, tells a partner to stop, or gives disk advice for a load problem.
        calls = {"J1": {"room": "R", "provider": "claude", "task_id": "G86", "phase": "work"},
                 "J2": {"room": "R", "provider": "codex", "task_id": "G87", "phase": "work"},
                 "J3": {"room": "S", "provider": "claude~x2", "task_id": None, "phase": "review"}}
        pool_of_nine = [{"command": "Python", "count": 9, "cpu_percent": 870, "memory_mb": 9300}]
        snapshot = machine(free_gb=18.4, load=(96.0, 80.0, 60.0), pressure="critical", calls={
            "J1": {"processes": 12, "cpu_percent": 880, "memory_mb": 9500, "heavy": pool_of_nine},
            "J2": {"processes": 3, "cpu_percent": 40, "memory_mb": 800, "heavy": []},
            "J3": {"processes": 1, "cpu_percent": 1, "memory_mb": 90, "heavy": []}},
            others=[{"command": "Xcode", "count": 1, "cpu_percent": 120, "memory_mb": 4096}])
        heading, text = machine_state.notice(snapshot, ["disk", "load"], {"disk": 1, "load": 1}, "J2", calls, "R", (720, 31.2))
        self.assertEqual(heading, "Machine: free disk space is low; this computer is overloaded")
        self.assertEqual(text.splitlines(), [
            "Free disk space: 18.4 GB of 926 GB (holds partner workspaces, temporary files), 31.2 GB 12 minutes ago.",
            "Load: 96 over the last minute, 80 over five, on 14 cores. Memory pressure: critical.",
            "Your call: 3 processes, 40% CPU, 800 MB.",
            "Other calls: claude, this room, task G86: 880% CPU, 9.3 GB, mostly 9 × Python at 870% CPU and 9.1 GB; "
            "claude~x2, another room, review: 1% CPU, 90 MB.",
            "Other programs: 1 × Xcode at 120% CPU and 4.0 GB.",
            "Nothing is stopped or slowed for you; how you go on is yours to decide. Delete large temporary files of yours "
            "(frames, renders, caches) that you no longer need, and do not start work that writes many gigabytes until "
            "there is room. If your processes are among the heavy ones, fewer workers would leave room for the others."])
        heading, text = machine_state.notice(snapshot, ["load"], {"load": 1}, "J1", calls, "R")
        self.assertEqual(heading, "Machine: this computer is overloaded")
        self.assertIn("Your call: 12 processes, 880% CPU, 9.3 GB, mostly 9 × Python at 870% CPU and 9.1 GB.", text)
        self.assertNotIn("temporary files of yours", text)
        self.assertNotIn("minutes ago", text)


class MachineInCalls(pool.PoolService):
    # The pool's own cases run in test_task_pool; here only the cases below.
    locals().update({name: None for name in dir(pool.PoolService) if name.startswith("test_")})

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.service.store.parallel_limits = lambda: {"claude": 2, "codex": 1}
        self.release = asyncio.Event()
        self.now = machine()
        self.roots_seen = []

        def sample(roots):
            self.roots_seen.append(dict(roots))
            calls = {job_id: {"processes": 4, "cpu_percent": 300, "memory_mb": 2048,
                              "heavy": [{"command": "Python", "count": 3, "cpu_percent": 290, "memory_mb": 1900}]}
                     for job_id in self.service._call_inboxes}
            return {**self.now, "calls": calls}
        self.service._machine_sample = sample

    async def until_released(self):
        return self.release.is_set()

    async def running_work(self, count):
        for _ in range(500):
            calls = [call for call in self.fake.calls if call["context"]["job"]["job_phase"] == "work"]
            if len(calls) >= count:
                return calls
            await asyncio.sleep(0.01)
        self.fail(f"fewer than {count} work calls started")

    @staticmethod
    def inbox(call):
        path = job_progress.inbox_path(call["progress_file"])
        return path.read_text() if path.exists() else ""

    async def test_a_call_starts_knowing_the_machine_and_what_the_calls_before_it_run(self):
        # Catches a partner that starts an all-core pool blind to the call already running one.
        self.service.store.parallel_limits = lambda: {"claude": 1, "codex": 1}
        self.plan = [plan("T1"), plan("T2"), plan("T3")]
        self.holds["T1"] = self.until_released  # T1 runs on; T2 ends, and its partner takes T3
        self.now = machine(free_gb=41.5, load=(30.0, 25.0, 20.0))
        await self.create(["claude", "codex"])
        calls = await self.running_work(3)
        for call in calls:
            self.assertIn(room_prompts.MACHINE_INSTRUCTION.strip(), call["prompt"])
            view = call["context"]["machine"]
            self.assertEqual((view["cores"], view["load_average"], view["disk"][0]["free_gb"]), (14, [30.0, 25.0, 20.0], 41.5))
        by_task = {call["context"]["task"]["id"]: call for call in calls}
        self.assertEqual([item["doing"] for item in by_task["T1"]["context"]["machine"]["other_calls"]
                          if item["doing"] == "task T1"], [], "a call is not its own neighbour")
        later = by_task["T3"]["context"]["machine"]["other_calls"]
        self.assertIn({"session": by_task["T1"]["context"]["self"], "room": "this room", "doing": "task T1",
                       "cpu_percent": 300, "memory_mb": 2048,
                       "heavy": [{"command": "Python", "count": 3, "cpu_percent": 290, "memory_mb": 1900}]}, later)
        self.release.set()
        await self.settle()

    async def test_running_calls_hear_when_the_disk_gets_low_once_and_again_when_it_is_nearly_full(self):
        # Catches the real freeze: partners kept writing frames while the disk went from 97 GB to 11 GB.
        self.plan = [plan("T1"), plan("T2")]
        for task in self.plan:
            self.holds[task["id"]] = self.until_released
        await self.create(["claude", "codex"])
        calls = await self.running_work(2)
        self.assertEqual(await self.service._tell_calls_about_machine(), [], "a healthy machine is no news")
        self.now = machine(free_gb=25.0)
        self.assertEqual(len(await self.service._tell_calls_about_machine()), 2)
        self.assertEqual(await self.service._tell_calls_about_machine(), [], "told once")
        for call in calls:
            text = self.inbox(call)
            self.assertTrue(text.startswith("## Machine: free disk space is low\nFree disk space: 25.0 GB of 926 GB"), text)
            self.assertIn("Your call: 4 processes, 300% CPU, 2.0 GB, mostly 3 × Python at 290% CPU and 1.9 GB.", text)
            self.assertIn("Delete large temporary files of yours", text)
        self.now = machine(free_gb=12.0)
        await self.service._tell_calls_about_machine()
        for call in calls:
            self.assertEqual(self.inbox(call).count("## Machine:"), 2)
            self.assertIn("## Machine: the disk is nearly full\nFree disk space: 12.0 GB", self.inbox(call))
        state = await self.state()
        self.assertEqual(sorted(event["inbox_kind"] for event in state["events"] if event["kind"] == "call_inbox_delivered"),
                         ["machine_state"] * 4)
        self.release.set()
        await self.settle()

    async def test_the_host_looks_on_its_own_while_calls_run_and_stops_when_they_end(self):
        # Catches a watch that never starts (no note ever arrives) or one left looking after the last call.
        self.plan = [plan("T1")]
        self.holds["T1"] = self.until_released
        self.now = machine(load=(60.0, 40.0, 30.0))
        with patch.object(room_service, "MACHINE_POLL_SECONDS", 0.02):
            await self.create(["claude", "codex"])
            [call] = await self.running_work(1)
            for _ in range(300):
                if self.inbox(call):
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(self.inbox(call).startswith("## Machine: this computer is overloaded\n"), self.inbox(call))
            self.assertIn("fewer workers would leave room for the others", self.inbox(call))
            self.release.set()
            await self.settle()
            for _ in range(300):
                if self.service._machine_task is None or self.service._machine_task.done():
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(self.service._machine_task.done())
        self.assertEqual(self.service._call_pids, {})

    async def test_a_call_is_counted_by_the_process_its_cli_runs_as(self):
        # Catches the launched PID never reaching the watch: every partner's pool shown as "other programs".
        self.plan = [plan("T1")]
        self.holds["T1"] = self.until_released
        await self.create(["claude", "codex"])
        [call] = await self.running_work(1)
        call["on_process"](4321)
        await self.service._refresh_machine(fresh_seconds=0)
        self.assertIn({self.fake_job_id(call): 4321}, self.roots_seen)
        self.release.set()
        await self.settle()
        self.assertEqual(self.service._call_pids, {}, "an ended call's PID is not counted as a later process's")

    async def test_a_starting_call_has_its_rooms_state_computed_before_anyone_opens_the_room(self):
        # Catches the window's first read after a restart waiting for the whole state (see _keep_state_warm).
        warmed = []
        self.service._keep_state_warm = warmed.append
        self.plan = [plan("T1")]
        self.holds["T1"] = self.until_released
        await self.create(["claude", "codex"])
        await self.running_work(1)
        self.assertIn(self.room_id, warmed)
        self.release.set()
        await self.settle()

    def fake_job_id(self, call):
        return next(job_id for job_id, inbox in self.service._call_inboxes.items() if inbox["path"] == call["progress_file"])


if __name__ == "__main__":
    unittest.main()
