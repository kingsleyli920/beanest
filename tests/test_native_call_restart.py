"""A partner's work call outlives the service that started it (an upgrade, the
app quitting): real SQLite, real private trees, real invoke_native and runner,
and a real process standing in for the Claude Code CLI. The other calls of the
room are the synthetic transport of test_native_room_service."""
import asyncio
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from local_agent_coordinator import native_adapters
from local_agent_coordinator.agent_registry import default_registry
from local_agent_coordinator.room_service import RoomService
import test_native_room_service as native_tests
from test_native_room_service import NativeTransport

ROOT = Path(__file__).resolve().parents[1]
TOOLS = 5   # tool calls the CLI stand-in makes, 3 before the restart and 2 after it


class DurableTransport(NativeTransport):
    """Synthetic calls, except Claude's work call: the real adapter runs the CLI stand-in."""

    async def __call__(self, agent, prompt, cwd, session_id=None, timeout=None, durable=None, **options):
        context = json.loads(prompt.split("CONTEXT DATA:\n", 1)[1])
        if agent == "claude" and context["job"]["job_phase"] == "work":
            self.real = getattr(self, "real", 0) + 1
            return await native_adapters.invoke_native(agent, prompt, cwd, session_id=session_id, timeout=timeout,
                                                       durable=durable, **options)
        return await super().__call__(agent, prompt, cwd, session_id=session_id, timeout=timeout, **options)


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    table = native_adapters._processes()
    return pid not in table or "Z" in table[pid][3]


async def until(condition, seconds=20, message="condition never held"):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(message)
        await asyncio.sleep(0.02)


class NativeCallRestartTests(unittest.IsolatedAsyncioTestCase):
    settle = native_tests.NativeRoomServiceTests.settle
    handler = native_tests.NativeRoomServiceTests.handler

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "main.py").write_text("VALUE = 1\n")
        (self.source / "notes.md").write_text("Original notes.\n")
        self.gate, self.starts, self.ready = self.root / "go", self.root / "starts", self.root / "ready"
        self.stub = self.root / "claude"
        self.stub.write_text(f'''#!{sys.executable}
import json, os, sys, time, uuid
if "status" in sys.argv:
    print(json.dumps({{"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "max"}}))
    sys.exit(0)
with open({str(self.starts)!r}, "a") as file:
    file.write(str(os.getpid()) + "\\n")
sys.path[:0] = [{str(ROOT / "src")!r}, {str(ROOT / "tests")!r}]
prompt = sys.stdin.read()
context, _ = json.JSONDecoder().raw_decode(prompt.split("CONTEXT DATA:\\n", 1)[1])
from test_native_room_service import native_reply
session = sys.argv[sys.argv.index("--resume") + 1] if "--resume" in sys.argv else str(uuid.uuid4())
def emit(event):
    print(json.dumps(event), flush=True)
def tool(index):
    emit({{"type": "assistant", "message": {{"content": [{{"type": "tool_use", "id": f"tool-{{index}}", "name": "Bash",
                                                       "input": {{"command": f"step {{index}}"}}}}]}}}})
    emit({{"type": "user", "message": {{"content": [{{"type": "tool_result", "tool_use_id": f"tool-{{index}}",
                                                   "content": f"output {{index}}", "is_error": False}}]}}}})
    time.sleep(0.05)
emit({{"type": "system", "subtype": "init", "session_id": session}})
for index in range(3):
    tool(index)
with open("main.py", "w") as file:
    file.write("VALUE = 2\\n")
open({str(self.ready)!r}, "w").close()
while not os.path.exists({str(self.gate)!r}):
    time.sleep(0.02)
for index in range(3, {TOOLS}):
    tool(index)
reply = native_reply(context, [{{"type": "complete", "task_id": context["task"]["id"], "result": "Updated main."}}],
                     unchanged=[{{"path": "notes.md", "reason": "Existing notes remain correct."}}])
emit({{"type": "result", "subtype": "success", "session_id": session, "structured_output": reply,
      "usage": {{"input_tokens": 3, "output_tokens": 2}}}})
''')
        self.stub.chmod(0o700)
        finder = patch.object(native_adapters.adapters, "find_claude", return_value=str(self.stub))
        finder.start()
        self.addCleanup(finder.stop)
        self.loop_errors = []
        loop = asyncio.get_running_loop()
        self.previous_exception_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda loop, context: self.loop_errors.append(context))
        self.fake = DurableTransport()
        self.fake.handler = self.handler
        self.service = self.make_service()
        self.registration = await self.service.register_project("Example", str(self.source), selection_kind="folder")

    async def asyncTearDown(self):
        await self.service.shutdown()
        # Whatever a test left running (a call a stopping service left for the next one).
        # Only by recorded identity: a PID that ended may already be another program's.
        for directory in (self.root / "native-calls").glob("*"):
            for _ in range(100):
                if not native_adapters.end_native_call(directory):
                    break
                await asyncio.sleep(0.05)
        await asyncio.sleep(0)
        asyncio.get_running_loop().set_exception_handler(self.previous_exception_handler)
        self.temp.cleanup()
        self.assertEqual(self.loop_errors, [])

    def make_service(self):
        return RoomService(self.root / "rooms.sqlite3", self.root / "workspaces", native_invoke=self.fake,
                           registry=default_registry())

    def started(self):
        return [int(line) for line in self.starts.read_text().split()] if self.starts.exists() else []

    def calls(self):
        return sorted((self.root / "native-calls").glob("*")) if (self.root / "native-calls").exists() else []

    async def room_mid_call(self):
        """Claude is in the middle of its work call, run by the CLI stand-in."""
        created = await self.service.create_room("Update the value.", "claude", str(uuid4()),
            mode="native_project", project_id=self.registration["project"]["id"], participants=["claude", "codex"],
            work_mode="build", runtime_settings={"permission": "workspace_write", "members": {}},
            execution_policy={"mode": "autonomous"})
        self.room_id = created["room"]["id"]
        await until(self.ready.exists, message="the work call never started")
        for _ in range(500):
            room = await self.service.read_room(self.room_id)
            if len([event for event in self.activity(room) if event.get("state") == "completed"]) >= 3:
                break
            await asyncio.sleep(0.02)
        else:
            self.fail("the call's tools were never shown")
        [pid] = self.started()
        return pid

    def following(self):
        """The service reads the call's output (it is past starting it, or taking it up again)."""
        call = getattr(self.service, "_worker_calls", {}).get((self.room_id, "claude"))
        return call is not None and call.following

    def activity(self, room):
        return [event for event in room["events"] if event["kind"] == "native_tool_activity" and event.get("sender") == "claude"]

    async def restart(self):
        await self.service.shutdown()
        self.service = self.make_service()

    async def finish(self):
        """Let the new service take the room up and the call end; the room then runs to its end."""
        await self.service.expire_tasks()
        self.gate.touch()
        for _ in range(100):
            await self.settle()
            room = await self.service.read_room(self.room_id)
            if room["objective"]["status"] in {"complete", "stopped", "interrupted", "needs_user"}:
                return room
            await asyncio.sleep(0.05)
        self.fail("the room never finished")

    def assert_completed_once(self, room, pid):
        errors = [(job["provider"], job["error"]) for job in room["jobs"] if job["error"]]
        self.assertEqual(errors, [])
        self.assertEqual(room["objective"]["status"], "complete", (room["team"], errors))
        self.assertIsNone(room["team"]["stop_reason"])
        kinds = [event["kind"] for event in room["events"]]
        self.assertNotIn("service_restarted_no_retry", [event.get("code") for event in room["events"]])
        self.assertEqual(kinds.count("native_call_resumed"), 1)
        # The CLI ran once; nothing was sent to it again.
        self.assertEqual(self.started(), [pid])
        self.assertEqual(self.fake.real, 1)
        self.assertTrue(gone(pid))
        [resumed] = {event["job_id"] for event in room["events"] if event["kind"] == "native_call_resumed"}
        work = [job for job in room["jobs"] if job["id"] == resumed]
        self.assertEqual([(job["provider"], job["status"]) for job in work], [("claude", "completed")])
        # Each tool the call used shows once, those from before the restart included.
        started = [event for event in self.activity(room) if event.get("job_id") == work[0]["id"] and event.get("state") == "started"]
        self.assertEqual(len(started), TOOLS, [event.get("description") for event in started])
        published = {file["path"]: file["content"] for file in self.service._project(self.room_id).files_for_paths(["main.py"])}
        self.assertEqual(published, {"main.py": "VALUE = 2\n"})
        self.assertEqual(self.calls(), [])

    async def test_a_restart_mid_call_leaves_the_call_running_and_the_next_service_finishes_it(self):
        # Catches: an upgrade or quit killing a partner's call (service_shutdown), the new
        # service restarting the room instead of following the call, or the call's work
        # being sent again.
        pid = await self.room_mid_call()
        await self.restart()
        self.assertFalse(gone(pid), "the call was ended when its service stopped")
        before = await self.service.read_room(self.room_id)
        self.assertEqual([job["error"] for job in before["jobs"] if job["error"]], [])
        self.assertEqual(before["room"]["status"], "running")
        room = await self.finish()
        self.assert_completed_once(room, pid)

    async def test_a_call_that_ends_while_no_service_runs_is_still_read_to_its_end(self):
        # Catches: a call that finished during the restart (the app was closed a while)
        # being lost or counted as interrupted.
        pid = await self.room_mid_call()
        await self.service.shutdown()
        self.gate.touch()
        await until(lambda: gone(pid))
        [directory] = self.calls()
        await until(lambda: (directory / "exit.json").exists())
        self.service = self.make_service()
        room = await self.finish()
        self.assert_completed_once(room, pid)

    async def test_two_restarts_in_one_call(self):
        # Catches: the second restart of one call losing it, or showing its tools twice.
        pid = await self.room_mid_call()
        await self.restart()
        await self.service.expire_tasks()
        await until(self.following)
        await self.restart()
        self.assertFalse(gone(pid))
        room = await self.finish()
        self.assertEqual([event["kind"] for event in room["events"]].count("native_call_resumed"), 2)
        self.assertEqual(self.started(), [pid])
        self.assertEqual(room["objective"]["status"], "complete")
        self.assertEqual(len([event for event in self.activity(room) if event.get("state") == "started"]), TOOLS)
        self.assertEqual(self.calls(), [])

    async def test_a_call_whose_process_is_gone_falls_back_to_the_restart_recovery(self):
        # Catches: a call killed while no service ran (a reboot) being waited for, or its
        # unknown result taken as a success.
        pid = await self.room_mid_call()
        await self.service.shutdown()
        [directory] = self.calls()
        launch = json.loads((directory / "launch.json").read_text())
        os.kill(launch["runner"]["pid"], signal.SIGKILL)
        os.killpg(pid, signal.SIGKILL)
        await until(lambda: gone(pid) and gone(launch["runner"]["pid"]))
        self.service = self.make_service()
        room = await self.service.read_room(self.room_id)
        self.assertIn("service_restarted", [job["error"] for job in room["jobs"]])
        self.assertIn("service_restarted_no_retry", [event.get("code") for event in room["events"]])
        self.assertNotIn("native_call_resumed", [event["kind"] for event in room["events"]])
        self.assertNotEqual(room["objective"]["status"], "complete")
        await self.service.expire_tasks()
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.started(), [pid])

    def assert_nothing_shown_as_running_without_a_call(self, room):
        """Every place the page says someone is working reads one of these fields. Each may
        say so only while the host itself has a call of that partner or task under way."""
        working = {job["id"]: job for job in room["jobs"] if job["status"] == "working"}
        busy = {job["provider"] for job in working.values()}
        self.assertEqual([member["id"] for member in room["members"]
                          if member["status"] == "working" and member["id"] not in busy], [])
        self.assertEqual([task["id"] for task in room["team"]["tasks"]
                          if task["status"] == "working" and task.get("call_running") is not True], [])
        if room["room"]["work_activity"]["state"] == "working":
            self.assertTrue(working, room["room"]["work_activity"])
        if room["room"]["status"] == "running":
            self.assertTrue([job for job in room["jobs"] if job["status"] in {"queued", "working"}], room["room"])
        self.assertEqual([entry["job_id"] for entry in room["native_executions"] if entry.get("status") == "working"], [])

    async def test_a_call_killed_while_followed_is_not_shown_as_still_running(self):
        # Catches: a partner's CLI that died mid-call (killed, crashed, out of memory) while the
        # page went on saying its task and its partner were working, as in another tool where
        # a dead worker's card read "in progress" for half an hour.
        pid = await self.room_mid_call()
        [claimed] = [job["id"] for job in (await self.service.read_room(self.room_id))["jobs"]
                     if job["provider"] == "claude" and job["status"] == "working"]
        os.killpg(pid, signal.SIGKILL)
        await until(lambda: gone(pid))
        for _ in range(500):
            room = await self.service.read_room(self.room_id)
            if next(job for job in room["jobs"] if job["id"] == claimed)["status"] != "working":
                break
            await asyncio.sleep(0.02)
        else:
            self.fail("the killed call was still shown as working")
        killed = next(job for job in room["jobs"] if job["id"] == claimed)
        # The CLI died between turns with no reply: the host cannot know what it did.
        self.assertEqual((killed["status"], killed["error"]), ("unknown", "protocol_turn_incomplete"))
        self.assertEqual([(task["id"], task["status"]) for task in room["team"]["tasks"]], [("T1", "unknown")])
        self.assertEqual({member["id"]: member["status"] for member in room["members"]}, {"claude": "unknown", "codex": "idle"})
        self.assertEqual(room["room"]["status"], "unknown")
        self.assertEqual(room["room"]["work_activity"]["state"], "idle")
        self.assert_nothing_shown_as_running_without_a_call(room)

    async def test_a_call_found_dead_after_a_restart_is_not_shown_as_still_running(self):
        # Catches: a call whose processes were gone when the service came back (a reboot, a
        # kill while the app was closed) still reading as working on its task, its partner
        # or the room list, because the room was taken up without anyone following the call.
        pid = await self.room_mid_call()
        await self.service.shutdown()
        [directory] = self.calls()
        launch = json.loads((directory / "launch.json").read_text())
        os.kill(launch["runner"]["pid"], signal.SIGKILL)
        os.killpg(pid, signal.SIGKILL)
        await until(lambda: gone(pid) and gone(launch["runner"]["pid"]))
        self.service = self.make_service()
        await self.service.expire_tasks()
        room = await self.service.read_room(self.room_id)
        self.assertEqual([(job["provider"], job["status"], job["error"]) for job in room["jobs"]],
                         [("claude", "completed", None), ("codex", "completed", None), ("claude", "interrupted", "service_restarted")])
        self.assertEqual([(task["id"], task["status"]) for task in room["team"]["tasks"]], [("T1", "interrupted")])
        self.assertEqual({member["id"]: member["status"] for member in room["members"]}, {"claude": "interrupted", "codex": "interrupted"})
        self.assertEqual(room["room"]["status"], "interrupted")
        self.assertEqual(room["room"]["work_activity"]["state"], "idle")
        self.assert_nothing_shown_as_running_without_a_call(room)

    async def test_a_record_this_service_cannot_read_falls_back_and_ends_the_call(self):
        # Catches: a newer app's record (unknown version) being followed by an older one,
        # or the call it describes being left running for ever.
        pid = await self.room_mid_call()
        await self.service.shutdown()
        [directory] = self.calls()
        record = json.loads((directory / "job.json").read_text())
        record["version"] = 99
        (directory / "job.json").write_text(json.dumps(record))
        self.service = self.make_service()
        room = await self.service.read_room(self.room_id)
        self.assertIn("service_restarted", [job["error"] for job in room["jobs"]])
        await self.service.expire_tasks()
        await until(lambda: gone(pid))
        await self.service.expire_tasks()
        self.assertEqual(self.calls(), [])

    async def test_the_users_stop_still_ends_the_call_at_once(self):
        # Catches: a call that may outlive its service also outliving the user's stop,
        # before or after a restart.
        pid = await self.room_mid_call()
        await self.restart()
        await self.service.expire_tasks()
        await until(self.following)
        stopped = await self.service.cancel_room(self.room_id)
        self.assertTrue(gone(pid))
        self.assertTrue(stopped["cancellation_confirmed"])
        self.assertEqual(self.calls(), [])
        room = await self.service.read_room(self.room_id)
        self.assertEqual([(job["provider"], job["status"], job["error"]) for job in room["jobs"]],
                         [("claude", "completed", None), ("codex", "completed", None), ("claude", "cancelled", None)])
        self.assertEqual(self.started(), [pid])

    async def test_a_room_with_other_work_running_is_stopped_as_before(self):
        # Catches: a room left half running (one call on, the rest stopped), which the
        # next service could not take up again, or its call left running unwatched.
        pid = await self.room_mid_call()
        # Another member is busy in something that cannot run on without the service
        # (a Kimi call, a call still being prepared).
        self.service._workers[(self.room_id, "codex")] = asyncio.create_task(asyncio.Event().wait())
        await self.service.shutdown()
        self.assertTrue(gone(pid))
        self.assertEqual(self.calls(), [])
        self.service = self.make_service()
        room = await self.service.read_room(self.room_id)
        self.assertEqual(room["team"]["stop_reason"], "service_shutdown")
        self.assertNotIn("native_call_resumed", [event["kind"] for event in room["events"]])

if __name__ == "__main__":
    unittest.main()
