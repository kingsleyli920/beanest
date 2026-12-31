"""A command a partner is waiting on forever is ended; the partner and busy commands are not.

Real processes stand in for a CLI and the commands it runs: a `cat` reading a
named pipe nobody writes to (the 九烛 room's Claude Code waited 27 hours on
/tmp/steam.pipe this way, and never read the user's messages), a busy loop,
and a child the CLI starts at launch the way it starts its MCP servers.
"""
import asyncio
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from local_agent_coordinator import native_adapters
from local_agent_coordinator import native_adapters as native

# The stand-in CLI: an MCP-like child at once, then after a pause the commands
# named on its command line, waiting for each and printing how each ended.
CLI = r'''
import subprocess, sys, time
server = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)", "fake-mcp-server"])
time.sleep(float(sys.argv[1]))
children = [subprocess.Popen(["/bin/sh", "-c", command]) for command in sys.argv[2:]]
for child in children:
    child.wait()
    print("ended", child.returncode, flush=True)
time.sleep(600)
'''


class StuckToolTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.pipe = self.directory / "steam.pipe"
        os.mkfifo(self.pipe)
        self.processes = []

    def tearDown(self):
        for process in self.processes:
            try:
                os.killpg(process.pid, 9)
            except ProcessLookupError:
                pass
            process.wait()
        # Helpers started in a group of their own outlive the stand-in's group.
        for pid, row in native_adapters._process_details().items():
            if self.directory.name in row[3]:
                try:
                    os.kill(pid, 9)
                except ProcessLookupError:
                    pass

    def launch(self, *commands, delay=1.5, expected=None):
        process = subprocess.Popen([sys.executable, "-c", CLI, str(delay), *commands], stdout=subprocess.PIPE,
                                   text=True, start_new_session=True)
        self.processes.append(process)
        # A hang guard, not a speed assertion: a loaded CI runner took over 15 s
        # to start the stand-in and its commands (2026-12-10, Python 3.14).
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            trees = native_adapters._tool_trees(process.pid, native_adapters._process_details())
            if len(trees) == (len(commands) if expected is None else expected):
                return process
            time.sleep(0.2)
        self.fail("the stand-in CLI did not start its commands")

    def alive(self, pid):
        return pid in native_adapters._process_details()

    def test_a_command_waiting_on_a_named_pipe_is_ended_and_the_cli_and_busy_work_are_not(self):
        with mock.patch.object(native_adapters, "_TOOL_START_GRACE_SECONDS", 1), \
                mock.patch.object(native_adapters, "STUCK_TOOL_IDLE_SECONDS", 3), \
                mock.patch.object(native_adapters, "STUCK_TOOL_CPU_SECONDS", 0.5):
            cli = self.launch(f"cat {self.pipe}", "python3 -c 'while True: pass'")
            table = native_adapters._process_details()
            trees = native_adapters._tool_trees(cli.pid, table)
            self.assertEqual(len(trees), 2, "the MCP-like child started at launch is not a command")
            self.assertFalse(any("fake-mcp-server" in table[root][3] for root, _ in trees))
            waiting = next(members for members in trees.values() if any("cat" in table[pid][3] for pid in members))
            busy = next(members for members in trees.values() if members is not waiting)
            watch = native_adapters._StuckTools(cli.pid)
            ended, deadline = [], time.monotonic() + 30
            while not ended and time.monotonic() < deadline:
                ended = watch.check()
                time.sleep(0.5)
            self.assertEqual(len(ended), 1, "only the command that stopped using CPU is ended")
            self.assertFalse(any(self.alive(pid) for pid in waiting))
            self.assertTrue(any(self.alive(pid) for pid in busy), "a busy command keeps running")
            self.assertTrue(self.alive(cli.pid), "the partner's own process is never touched")
            self.assertEqual(cli.stdout.readline().strip().split()[0], "ended", "the CLI sees its command end and carries on")

    def test_a_quiet_command_that_still_wakes_is_not_ended(self):
        # Catches the 九烛 perf room: a measurement script handed each save run to a game app
        # launched outside its process tree and only read its progress once a minute. Its own
        # tree used under 2 CPU-seconds in 30 minutes and it was ended mid-group as stuck.
        # Here a poller (a script waiting on another program's file or lock) stands in for it.
        with mock.patch.object(native_adapters, "_TOOL_START_GRACE_SECONDS", 1), \
                mock.patch.object(native_adapters, "STUCK_TOOL_IDLE_SECONDS", 3), \
                mock.patch.object(native_adapters, "STUCK_TOOL_CPU_SECONDS", 0.5):
            cli = self.launch(f"cat {self.pipe}", "python3 -c 'import time\nwhile True: time.sleep(0.3)' quiet-poller")
            table = native_adapters._process_details()
            trees = native_adapters._tool_trees(cli.pid, table)
            quiet = next(members for members in trees.values() if any("quiet-poller" in table[pid][3] for pid in members))
            watch = native_adapters._StuckTools(cli.pid)
            ended, deadline = [], time.monotonic() + 9
            while time.monotonic() < deadline:
                ended += watch.check()
                time.sleep(0.5)
            self.assertEqual(len(ended), 1, "only the command blocked on the pipe is ended")
            self.assertTrue(all(self.alive(pid) for pid in quiet), "the quiet command that keeps waking runs on")
            self.assertLess(sum(native_adapters._process_details()[pid][2] for pid in quiet), 0.5,
                            "the quiet command really used less CPU than the old idle line")

    def blocked_behind(self, helper_code, tag):
        """A command that starts a helper in a process group of its own, as Playwright starts
        Chrome, then blocks on the pipe the way the hung check script blocked on a page."""
        script = self.directory / f"{tag}.py"
        script.write_text(
            "import subprocess, sys\n"
            f"subprocess.Popen([sys.executable, '-c', {helper_code!r}, '{tag}-helper-{self.directory.name}'], "
            "start_new_session=True)\n"
            f"open({str(self.pipe)!r}).read()\n")
        return f"python3 {script} {tag}"

    def test_a_command_blocked_while_the_browser_it_started_keeps_waking_is_ended(self):
        # Catches the 九烛 room (2026-12-30): Claude Code's `node check_preview.cjs verify` waited
        # 26 hours on a page that never answered, using 3 CPU-seconds. Its headless Chrome, a group
        # of its own, woke on its own timers, so the whole tree never looked idle and nothing ended it.
        with mock.patch.object(native_adapters, "_TOOL_START_GRACE_SECONDS", 1), \
                mock.patch.object(native_adapters, "STUCK_TOOL_IDLE_SECONDS", 3), \
                mock.patch.object(native_adapters, "STUCK_TOOL_CPU_SECONDS", 0.5), \
                mock.patch.object(native_adapters, "STUCK_TOOL_HELPER_CPU_SECONDS", 2.0):
            cli = self.launch(self.blocked_behind("import time\nwhile True: time.sleep(0.2)", "waking"))
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                table = native_adapters._process_details()
                helper = [pid for pid, row in table.items() if "waking-helper" in row[3]]
                if helper:
                    break
                time.sleep(0.2)
            self.assertEqual(len(helper), 1)
            self.assertNotEqual(table[helper[0]][4], table[cli.pid][4], "the helper runs in a group of its own")
            watch = native_adapters._StuckTools(cli.pid)
            ended, deadline = [], time.monotonic() + 30
            while not ended and time.monotonic() < deadline:
                ended = watch.check()
                time.sleep(0.5)
            self.assertEqual(len(ended), 1, "the blocked command is ended though its helper keeps waking")
            self.assertFalse(self.alive(helper[0]), "the helper it started is ended with it")
            self.assertTrue(self.alive(cli.pid))
            self.assertEqual(cli.stdout.readline().strip().split()[0], "ended")

    def test_a_command_waiting_on_busy_work_it_started_in_its_own_group_is_not_ended(self):
        # Catches the helper rule overreaching: a script that hands a long render to a browser or
        # an engine it started in a group of its own sits idle itself while that work runs.
        with mock.patch.object(native_adapters, "_TOOL_START_GRACE_SECONDS", 1), \
                mock.patch.object(native_adapters, "STUCK_TOOL_IDLE_SECONDS", 6), \
                mock.patch.object(native_adapters, "STUCK_TOOL_CPU_SECONDS", 0.5), \
                mock.patch.object(native_adapters, "STUCK_TOOL_HELPER_CPU_SECONDS", 0.5):
            # The window is wide against the line so a loaded runner, giving the busy helper a
            # fraction of a core, still shows its work well within it.
            cli = self.launch(self.blocked_behind("while True: pass", "busy"))
            watch = native_adapters._StuckTools(cli.pid)
            ended, deadline = [], time.monotonic() + 15
            while time.monotonic() < deadline:
                ended += watch.check()
                time.sleep(0.5)
            self.assertEqual(ended, [], "a command whose helper is working is not stuck")
            table = native_adapters._process_details()
            self.assertTrue(any("busy-helper" in row[3] for row in table.values()), "the busy helper still runs")

    def test_where_the_system_says_nothing_the_cpu_line_still_ends_a_blocked_command(self):
        # Catches the fallback being lost: with no run counts, the pipe reader must still end.
        with mock.patch.object(native_adapters, "_TOOL_START_GRACE_SECONDS", 1), \
                mock.patch.object(native_adapters, "STUCK_TOOL_IDLE_SECONDS", 3), \
                mock.patch.object(native_adapters, "STUCK_TOOL_CPU_SECONDS", 0.5), \
                mock.patch.object(native_adapters, "_times_run", lambda pid: None):
            cli = self.launch(f"cat {self.pipe}")
            watch = native_adapters._StuckTools(cli.pid)
            ended, deadline = [], time.monotonic() + 30
            while not ended and time.monotonic() < deadline:
                ended = watch.check()
                time.sleep(0.5)
            self.assertEqual(len(ended), 1)

    def test_run_counts_hold_still_only_for_a_blocked_process(self):
        # Catches a run count that moves while a process is blocked (it would never end anything)
        # or that stays still while a process polls (it would end working commands).
        blocked = subprocess.Popen(["/bin/sh", "-c", f"exec cat {self.pipe}"], start_new_session=True)
        polling = subprocess.Popen([sys.executable, "-c", "import time\nwhile True: time.sleep(0.2)"],
                                   start_new_session=True)
        self.processes += [blocked, polling]
        time.sleep(1)
        before = {"blocked": native_adapters._times_run(blocked.pid), "polling": native_adapters._times_run(polling.pid)}
        time.sleep(2)
        after = {"blocked": native_adapters._times_run(blocked.pid), "polling": native_adapters._times_run(polling.pid)}
        self.assertIsNotNone(before["blocked"])
        self.assertEqual(before["blocked"], after["blocked"])
        self.assertNotEqual(before["polling"], after["polling"])

    def test_the_user_can_end_the_running_commands_and_the_cli_carries_on(self):
        with mock.patch.object(native_adapters, "_TOOL_START_GRACE_SECONDS", 1):
            # A server the CLI starts later (an MCP server it connects on demand) is not a command either.
            cli = self.launch(f"cat {self.pipe}", "exec python3 -c 'import time; time.sleep(600)' late-mcp-server", expected=1)
            time.sleep(0.5)
            self.assertEqual(native_adapters.interrupt_tools(cli.pid), 1)
            self.assertEqual(cli.stdout.readline().strip(), "ended -15")
            self.assertTrue(self.alive(cli.pid))
            running = native_adapters._process_details().values()
            self.assertTrue(any("fake-mcp-server" in row[3] for row in running), "the CLI's own servers keep running")
            self.assertTrue(any("late-mcp-server" in row[3] for row in running), "a server started later keeps running")
            self.assertEqual(native_adapters.interrupt_tools(cli.pid), 0, "nothing left to end")

    def test_cpu_time_formats(self):
        self.assertEqual(native_adapters._cpu_seconds("0:01.50"), 1.5)
        self.assertEqual(native_adapters._cpu_seconds("1:02:03.00"), 3723.0)
        self.assertEqual(native_adapters._cpu_seconds("2-01:00:00"), 2 * 86400 + 3600)
        self.assertIsNone(native_adapters._cpu_seconds("n/a"))


class CliHelperTests(unittest.TestCase):
    def test_helpers_from_the_cli_bundle_are_not_commands_but_what_it_runs_is(self):
        # Catches the 九烛 room: Codex's own node_repl and codex-code-mode-host, started from
        # ChatGPT.app after launch and idle between uses, were ended as stuck commands every 30
        # minutes for nine days. Command lines are copied from that room's process table.
        codex = ("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/../CodexCLI.app/Contents/MacOS/codex "
                 "exec --json --skip-git-repo-check -s danger-full-access")
        late = 1000.0 + 600
        table = {
            100: (1, 1000.0, 1.0, codex),
            101: (100, late, 0.1, "/Applications/ChatGPT.app/Contents/Resources/cua_node/bin/node_repl"),
            102: (100, late, 0.1, "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex-code-mode-host"),
            103: (100, late, 0.6, "npm exec @elgato/mcp-server@0.1.5   "),
            104: (100, late, 0.0, "/bin/zsh -lc cat /tmp/steam.pipe"),
            105: (100, late, 0.0, "cat /tmp/steam.pipe"),  # a shell that exec'd its single command
            106: (100, late, 0.0, codex + " resume"),       # the CLI run again as a command
        }
        roots = {root for root, _ in native._tool_trees(100, table)}
        self.assertEqual(roots, {104, 105, 106})
        # Claude Code runs from a plain path: nothing is a helper by bundle there.
        claude = {200: (1, 1000.0, 1.0, "/Users/someone/bin/claude -p --output-format stream-json"),
                  201: (200, late, 0.0, "/bin/zsh -c source /tmp/snapshot.sh && eval 'sleep 999'")}
        self.assertEqual({root for root, _ in native._tool_trees(200, claude)}, {201})
        # A bundle path with a space is not split into a bogus bundle.
        self.assertIsNone(native._cli_bundle("/Applications/Some App.app/Contents/MacOS/cli exec"))


from tests import test_partner_resolved_blocks as blocks  # noqa: E402


class InterruptStoreTests(blocks.PartnerResolvedBlockStoreTests):
    # The block cases run in test_partner_resolved_blocks; here only the cases below.
    locals().update({name: None for name in dir(blocks.PartnerResolvedBlockStoreTests) if name.startswith("test_")})

    def test_only_a_working_call_with_a_recorded_process_can_be_interrupted(self):
        # Catches the button ending the process of another room's call, of a finished call, or of nothing.
        room = self.plan(paths=True)
        job = self.store.claim(room, "claude")
        self.assertIsNone(self.store.native_call_process(room, job["id"]), "no process recorded yet")
        self.store.record_native_process(job["id"], 4242)
        self.assertEqual(self.store.native_call_process(room, job["id"]), 4242)
        self.assertIsNone(self.store.native_call_process(self.plan(paths=True), job["id"]), "another room's call")
        self.store.record_tool_interrupted(job["id"], reason="user", commands=1)
        self.store.record_tool_interrupted(job["id"], reason="idle", commands=1, idle_seconds=1800)
        said = [(event["sender"], event["reason"], event["commands"], event.get("idle_seconds"))
                for event in self.events(room, "native_tool_interrupted")]
        self.assertEqual(said, [("user", "user", 1, None), ("system", "idle", 1, 1800)])
        self.finish(job, [])
        self.assertIsNone(self.store.native_call_process(room, job["id"]), "a finished call has nothing to interrupt")


if __name__ == "__main__":
    unittest.main()
