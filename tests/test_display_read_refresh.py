"""Display reads are computed on threads, never on the loop that answers every
request; past their expiry they answer at once and are computed again; the room
list reads only what its rows show.

Synthetic rooms on a real SQLite store; no provider calls."""
import asyncio
import itertools
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from local_agent_coordinator import room_service
from local_agent_coordinator.collaboration_view import collaboration_view
from local_agent_coordinator.folder_workspace import FolderWorkspace
from local_agent_coordinator.room_service import RoomService, _outcome_reads_files
from test_room_service import FakeInvoke
from wait_support import poll_async, within
import test_checkpoint_revisions as revisions
import test_native_room_service as native


GOAL = "A fictional goal whose words must never reach the log"


class DisplayFixture:
    """Rooms on a real service whose display computations can be held on their thread."""

    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.service = RoomService(self.root / "rooms.sqlite3", self.root / "workspaces", invoke=FakeInvoke())
        self.log = self.root / "slow-reads.jsonl"
        self.answering = threading.current_thread()
        self.computed = []      # (room, whether the thread that answers computed it)
        self.gates = {}         # room -> threading.Event its computations on a thread wait for
        self.entered = {}       # room -> threading.Event set when one reaches its gate
        self.outcome = [None]   # an outcome state no record tells of, when set
        snapshot = self.service._snapshot
        def counted(room_id, **kwargs):
            self.computed.append((room_id, threading.current_thread() is self.answering))
            return snapshot(room_id, **kwargs)
        self.service._snapshot = counted
        view = room_service.collaboration_view
        def shown(snapshot, *args, **kwargs):
            state = self.outcome[0]   # read before waiting, as a computation reads the room
            room = snapshot["room"]["id"]
            if room in self.gates and threading.current_thread() is not self.answering:
                self.entered[room].set()
                self.gates[room].wait(10)
            result = view(snapshot, *args, **kwargs)
            if state is not None:
                result["outcome"]["state"] = state
            return result
        # Every list row is kept, however quickly it was computed.
        for patcher in (patch.object(room_service, "_LISTED_REUSE_MIN_COST", 0),
                        patch.object(room_service, "collaboration_view", shown)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        for gate in self.gates.values():
            gate.set()
        await self.refreshed()
        await self.service.shutdown()
        self.directory.cleanup()

    def hold(self, room_id):
        """Computations of this room on a thread wait, from now until released."""
        self.gates[room_id], self.entered[room_id] = threading.Event(), threading.Event()
        return self.gates[room_id]

    async def reached(self, room_id):
        """Until a computation of this room waits at its gate."""
        self.assertTrue(await within(asyncio.to_thread(self.entered[room_id].wait, 5), 6),
                        "no computation of the room reached its gate")

    async def room(self):
        created = await self.service.create_room(GOAL, "claude", str(uuid4()),
                                                 participants=["claude", "codex"], collaboration=True)
        async def idle():
            while any(not task.done() for task in self.service._workers.values()):
                await asyncio.sleep(0.005)
        await within(idle(), 2)
        return created["room"]["id"]

    async def listed(self):
        return {room["id"]: room for room in (await self.service.list_rooms())["rooms"]}

    async def refreshed(self):
        await poll_async(lambda: not self.service._display_flights, timeout=10,
                         describe=lambda _: "a display computation on a thread never finished")

    def record(self, room_id, kind, **fields):
        with self.service.store._connection(write=True) as db:
            self.service.store._event(db, room_id, kind, **fields)

    def expire(self, room_id, name="listed", past=0.01):
        """As if the kept value's time had run out this long ago."""
        with self.service._display_lock:
            version, _, value = self.service._display_reads[(name, room_id)]
            self.service._display_reads[(name, room_id)] = (version, time.monotonic() - past, value)

    def advance(self, seconds):
        """As if this much time had passed for every kept value."""
        with self.service._display_lock:
            for key, (version, expires, value) in list(self.service._display_reads.items()):
                self.service._display_reads[key] = (version, expires - seconds, value)

    def why(self, room_id):
        """How the last list read got this room's row: (read, why)."""
        row = self.rows()[room_id[:8]]
        return row["read"], row.get("why")

    def lines(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def rows(self):
        """What each row of the last list read did, from its log line."""
        return [line for line in self.lines() if line["read"] == "list"][-1]["rows"]


class DisplayReadRefreshTests(DisplayFixture, unittest.IsolatedAsyncioTestCase):
    async def test_a_partner_writing_in_one_room_computes_only_that_rooms_row(self):
        # Catches: one room's write recomputing every room's row. The real stalls were first put
        # down to partners' writes (2026-12-14); their calls record into the service directly,
        # never through a request (no room MCP runs beside them), and what they record moves
        # only their own room's version. A call's progress stream moves nothing.
        first, second = await self.room(), await self.room()
        with patch.object(room_service, "_SLOW_READ_SECONDS", 0):
            await self.listed()
            self.computed.clear()
            self.record(first, "message", sender="claude", recipient="all", text="A fictional note.", native_progress=True)
            self.record(second, "native_tool_activity", sender="codex", job_id=str(uuid4()), tool="fictional")
            await self.listed()
            rows = self.rows()
        self.assertEqual(self.computed, [(first, False)])
        self.assertEqual(rows[first[:8]]["read"], "computed")
        self.assertEqual(rows[first[:8]]["why"], "version")
        self.assertEqual(rows[second[:8]], {"read": "reused"})

    async def test_a_poll_every_three_seconds_computes_no_row_on_the_thread_that_answers(self):
        # Catches the measured cause of the list stalls (slow-reads.jsonl, 2026-12-14): every
        # long room's row expired 10 s after it was computed, so a window polling every 3 s
        # recomputed all of them on the shared loop at every fourth poll, 12.0 s apart to the
        # tenth, 0.5-2.7 s each time. That fourth poll now answers with the rows it had, and
        # each row is computed again on a thread, as often as before.
        first, second = await self.room(), await self.room()
        await self.listed()
        self.computed.clear()
        for _ in range(20):    # one minute of polls
            self.advance(3)
            await self.listed()
            await self.refreshed()
        self.assertEqual([room for room, here in self.computed if here], [])
        refreshed = [room for room, here in self.computed if not here]
        self.assertEqual(sorted(refreshed), sorted([first] * 5 + [second] * 5))

    async def test_an_expired_row_answers_with_what_it_had_and_the_next_read_shows_the_refresh(self):
        # Catches: a stale row computed again on the thread that answers, or the refresh's
        # finding never shown (what no record tells of, such as a partner's quota, would then
        # show only when the room next records something).
        room = await self.room()
        self.outcome[0] = "before"
        with patch.object(room_service, "_SLOW_READ_SECONDS", 0):
            self.assertEqual((await self.listed())[room]["outcome_state"], "before")
            self.outcome[0] = "after"
            self.computed.clear()
            self.assertEqual((await self.listed())[room]["outcome_state"], "before")
            self.assertEqual(self.rows()[room[:8]], {"read": "reused"})
            self.expire(room)
            self.assertEqual((await self.listed())[room]["outcome_state"], "before")
            self.assertEqual(self.rows()[room[:8]], {"read": "stale"})
            await self.refreshed()
            self.assertEqual(self.computed, [(room, False)])
            self.assertEqual((await self.listed())[room]["outcome_state"], "after")
            self.assertEqual(self.rows()[room[:8]], {"read": "reused"})
        self.assertEqual(self.computed, [(room, False)])
        refresh = [line for line in self.lines() if line["read"] == "listed_refresh"]
        self.assertEqual(len(refresh), 1)
        self.assertEqual((refresh[0]["room_id"], refresh[0]["reused"], refresh[0]["loop_ms"]), (room, False, 0))

    async def test_a_refresh_that_ends_after_a_request_acted_is_not_kept(self):
        # Catches: a refresh that read the room before a request acted putting its older value
        # back after the request dropped it, so the user's own action did not show on the next
        # read.
        room = await self.room()
        self.outcome[0] = "before"
        await self.listed()
        gate = self.hold(room)
        self.expire(room)
        self.assertEqual((await self.listed())[room]["outcome_state"], "before")   # the refresh now waits
        await self.reached(room)
        self.outcome[0] = "after"
        self.service.display_changed()      # what every request that acts does, before and after
        gate.set()
        await self.refreshed()
        self.computed.clear()
        with patch.object(room_service, "_SLOW_READ_SECONDS", 0):
            self.assertEqual((await self.listed())[room]["outcome_state"], "after")
            self.assertEqual(self.why(room), ("computed", "cleared"))
        self.assertEqual(self.computed, [(room, False)])

    async def test_something_recorded_while_a_refresh_ran_is_computed_afresh(self):
        # Catches: a refresh dated by the room's version after it ended, which would keep a
        # value computed before a record it never saw (a message, a finished task).
        room = await self.room()
        await self.listed()
        gate = self.hold(room)
        self.expire(room)
        await self.listed()
        await self.reached(room)
        self.record(room, "warning", sender="system", code="fictional_test_warning")
        gate.set()
        await self.refreshed()
        self.computed.clear()
        with patch.object(room_service, "_SLOW_READ_SECONDS", 0):
            await self.listed()
            self.assertEqual(self.why(room), ("computed", "version"))
        self.assertEqual(self.computed, [(room, False)])

    async def test_a_failed_refresh_leaves_the_next_read_to_compute_afresh(self):
        # Catches: a refresh that failed on its thread leaving the old row shown until the
        # stale bound, or failing the read that started it.
        room = await self.room()
        before = (await self.listed())[room]
        snapshot, failures = self.service._snapshot, [1]
        def failing(room_id, **kwargs):
            if failures:
                failures.pop()
                raise room_service.RoomError("storage_unavailable")
            return snapshot(room_id, **kwargs)
        self.service._snapshot = failing
        self.expire(room)
        self.assertEqual((await self.listed())[room], before)
        await self.refreshed()
        self.assertEqual(failures, [])
        self.computed.clear()
        with patch.object(room_service, "_SLOW_READ_SECONDS", 0):
            await self.listed()
            self.assertEqual(self.why(room), ("computed", "failed"))
        self.assertEqual(self.computed, [(room, False)])

    async def test_a_row_past_the_stale_bound_waits_for_its_refresh_instead_of_answering_stale(self):
        # Catches: an old row shown without end while its refresh cannot finish; and a second
        # computation of the same row started beside the refresh already running.
        self.assertEqual(room_service._DISPLAY_STALE_SECONDS, 30)
        room = await self.room()
        self.outcome[0] = "before"
        await self.listed()
        gate = self.hold(room)
        self.outcome[0] = "after"
        self.expire(room)
        self.assertEqual((await self.listed())[room]["outcome_state"], "before")
        await self.reached(room)
        self.computed.clear()
        self.expire(room, past=31)
        with patch.object(room_service, "_SLOW_READ_SECONDS", 0):
            reading = asyncio.create_task(self.listed())
            await poll_async(lambda: self.service._display_flights[("listed", room)].urgent, timeout=5)
            self.assertFalse(reading.done())
            gate.set()
            self.assertEqual((await within(reading, 5))[room]["outcome_state"], "after")
            self.assertEqual(self.why(room), ("joined", "expired"))
        self.assertEqual(self.computed, [])

    async def test_an_expired_room_state_answers_at_once_and_still_points_at_the_newest_event(self):
        # Catches: the open room's state (a second on a long room) computed again on the shared
        # loop at every expiry, and a stale answer that stops the timeline at its old end.
        room = await self.room()
        self.outcome[0] = "before"
        with patch.object(room_service, "_DISPLAY_REUSE_MIN_COST", 0):
            first = await self.service.read_room_state(room)
            self.assertEqual(first["collaboration"]["outcome"]["state"], "before")
            self.outcome[0] = "after"
            self.record(room, "native_tool_activity", sender="codex", job_id=str(uuid4()), tool="fictional")
            self.computed.clear()
            self.expire(room, "state")
            stale = await self.service.read_room_state(room)
            self.assertEqual(stale, {**first, "through_seq": first["through_seq"] + 1})
            await self.refreshed()
            self.assertEqual(self.computed, [(room, False)])
            shown = await self.service.read_room_state(room)
        self.assertEqual(shown["collaboration"]["outcome"]["state"], "after")
        self.assertEqual(shown["through_seq"], first["through_seq"] + 1)
        self.assertEqual(self.computed, [(room, False)])

    async def test_the_list_line_says_what_each_row_did_in_words_and_times_only(self):
        # Catches: a list line that cannot tell a reused row from a recomputed one or why it
        # was recomputed, how long the computation took on its thread, how long the read held
        # the thread that answers, or that carries any of the room's own words.
        first, second = await self.room(), await self.room()
        with patch.object(room_service, "_SLOW_READ_SECONDS", 0):
            await self.listed()
            rows = self.rows()
            self.assertEqual({rows[first[:8]]["why"], rows[second[:8]]["why"]}, {"uncached"})
            self.assertTrue({"store", "collaboration"} <= set(rows[first[:8]]["phases_ms"]))
            self.assertEqual(set(rows[first[:8]]), {"read", "why", "thread_ms", "phases_ms"})
            self.assertGreaterEqual(rows[first[:8]]["thread_ms"], sum(rows[first[:8]]["phases_ms"].values()) - 1)
            await self.listed()
            self.assertEqual(self.rows(), {first[:8]: {"read": "reused"}, second[:8]: {"read": "reused"}})
            self.service.display_changed(first)
            await self.listed()
            rows = self.rows()
            self.assertEqual((rows[first[:8]]["read"], rows[first[:8]]["why"]), ("computed", "cleared"))
            self.assertEqual(rows[second[:8]], {"read": "reused"})
        self.service.display_changed()
        with patch.object(room_service, "_LISTED_REUSE_MIN_COST", 60), patch.object(room_service, "_SLOW_READ_SECONDS", 0):
            await self.listed()   # computed, and too quick to keep
            await self.listed()
            self.assertEqual(self.why(first), ("computed", "cheap"))
        line = self.lines()[-1]
        self.assertEqual(set(line), {"at", "read", "room_id", "reused", "total_ms", "loop_ms", "phases_ms", "counts", "rows"})
        self.assertLessEqual(line["loop_ms"], line["total_ms"])
        self.assertEqual(line["counts"], {"rooms": 2})
        self.assertTrue({"store", first[:8], second[:8]} <= set(line["phases_ms"]))
        self.assertNotIn("fictional goal", self.log.read_text())
        self.assertNotIn("fictional note", self.log.read_text())


def _task(identifier, status, **fields):
    return {"id": identifier, "title": "Fictional task " + identifier, "owner": "claude", "status": status,
            "dependencies": [], "write_paths": [], "result_files": [], "block_cause": None,
            "internal_replan_revision": None, "help_to": None, "block_ask": None, "blocked_reason": None,
            "capacity_attempts": 0, "review_kind": None, "result": "", "result_version": 1, "result_revision": 3,
            **fields}


class ListedOutcomeFilesTests(unittest.TestCase):
    def test_a_row_leaves_out_the_files_only_where_the_outcome_cannot_depend_on_them(self):
        # Catches: a list row that skips the project's files or an objective's delivered files
        # where collaboration_view reads them, so the list would call a round ready although a
        # delivered file has changed since, or an objective done although its delivery no longer
        # matches. Every room shape here is read with every kind of files, and wherever the row
        # skips them the state must be the same for all of them.
        delivered = {"path": "a.py", "sha256": "1" * 64}
        tasks = {"none": [],
                 "delivered": [_task("T1", "accepted", write_paths=["a.py"], result_files=[delivered])],
                 "delivered_and_working": [_task("T1", "accepted", write_paths=["a.py"], result_files=[delivered]),
                                           _task("T2", "working", write_paths=["b.py"])],
                 "blocked": [_task("T1", "blocked", blocked_reason="Fictional question?")]}
        projects = [None,
                    {"available": True, "revision": 3, "snapshot_sha256": "f" * 64, "files": [delivered]},
                    {"available": True, "revision": 3, "snapshot_sha256": "f" * 64,
                     "files": [{"path": "a.py", "sha256": "2" * 64}]},
                    {"available": False, "error": "project_unknown_workspace", "execution": "disabled"}]
        deliveries = [None, {"verified": True}, {"verified": False}]
        checked = {"python": {"id": "E1", "revision": 3, "snapshot_sha256": "f" * 64, "status": "completed",
                              "team_run_id": "R1", "result": {"status": "completed", "exit_code": 0, "cleanup_confirmed": True}}}
        skipped = depends = 0
        for mode, status, phase, objective, shape, active, accepted, executions in itertools.product(
                ("native_project", "project_folder", "python_sandbox"), ("working", "needs_user"),
                ("planning", "working", "ready_for_user", "stopped", "unknown", "interrupted", "cancelled"),
                (None, "running", "checkpoint", "paused", "needs_user", "complete", "awaiting_continue", "stopped", "interrupted"),
                tasks, (False, True), (None, 1.0), ((), ("python",))):
            def snapshot(project, delivery):
                value = {"room": {"mode": mode, "status": status, "work_mode": "build", "runtime_settings": None},
                         "team": {"phase": phase, "tasks": [dict(task) for task in tasks[shape]], "stop_reason": None, "run_id": "R1"},
                         "current_run": {"id": "R1", "accepted_at": accepted},
                         "executions": [checked[name] for name in executions], "jobs": [], "members": [],
                         "task_tokens": {}, "native_executions": [], "account_refused_by": None,
                         "objective": None if objective is None else {
                             "id": "O1", "status": objective, "pause_requested": False, "resume_requested": False,
                             "next_step": None, **({"delivery": delivery} if delivery is not None else {})}}
                if project is not None:
                    value["project"] = project
                return value
            states = {collaboration_view(snapshot(project, delivery), active=active)["outcome"]["state"]
                      for project in projects for delivery in deliveries}
            if _outcome_reads_files(snapshot(None, None), active):
                depends += len(states) > 1
            else:
                skipped += 1
                self.assertEqual(states, {collaboration_view(snapshot(None, None), active=active)["outcome"]["state"]},
                                 (mode, status, phase, objective, shape, active, accepted, executions))
        # The grid reaches both sides. Skipped: a paused, waiting or checkpointing objective in
        # every shape (4032), and a running one outside a finished round (1248).
        self.assertEqual(skipped, 5280)
        self.assertGreater(depends, 0)
        # One room whose state the files decide: a finished round whose delivered file changed.
        def finished_round(project):
            return collaboration_view({
                "room": {"mode": "native_project", "status": "working", "work_mode": "build", "runtime_settings": None},
                "team": {"phase": "ready_for_user", "tasks": [_task("T1", "accepted", write_paths=["a.py"], result_files=[delivered])],
                         "stop_reason": None, "run_id": "R1"},
                "current_run": {"id": "R1", "accepted_at": None}, "executions": [], "jobs": [], "members": [],
                "task_tokens": {}, "native_executions": [], "account_refused_by": None, "objective": None,
                **({"project": project} if project else {})}, active=False)["outcome"]["state"]
        self.assertEqual([finished_round(project) for project in projects],
                         ["needs_user", "ready_for_user", "needs_user", "needs_user"])


class ListedRowFilesTests(unittest.IsolatedAsyncioTestCase):
    """A real native room whose autonomous objective is running."""
    asyncSetUp = native.NativeRoomServiceTests.asyncSetUp
    asyncTearDown = native.NativeRoomServiceTests.asyncTearDown
    settle = native.NativeRoomServiceTests.settle
    handler = native.NativeRoomServiceTests.handler
    create = revisions.CheckpointRevisionTests.create

    async def asyncTearDown(self):
        # A starting call computes the room's state on a thread (_keep_state_warm):
        # let it end before the room's folders are removed under it.
        await poll_async(lambda: not self.service._display_flights, timeout=10)
        await native.NativeRoomServiceTests.asyncTearDown(self)

    async def read_list(self, room):
        """The room's list row, computed afresh, and how many file reads it made.

        Reads made by a state computation do not count: a starting call computes
        the room's state on a thread of its own (_keep_state_warm), which may be
        running while the list is read. That one reads the files; the list must not."""
        self.service.display_changed()
        reads = []
        display = FolderWorkspace.display_snapshot
        deliveries = self.service.store.objective_deliveries
        def listing():
            return threading.current_thread().name != "display-state"
        def project(workspace):
            if listing():
                reads.append("project")
            return display(workspace)
        def delivered(room_id):
            if listing():
                reads.append("deliveries")
            return deliveries(room_id)
        with patch.object(FolderWorkspace, "display_snapshot", project), \
                patch.object(self.service.store, "objective_deliveries", delivered):
            rows = (await self.service.list_rooms())["rooms"]
        return next(row for row in rows if row["id"] == room), reads

    async def test_a_working_room_lists_without_reading_its_files_and_lists_the_same(self):
        # Catches: the list reading a working room's whole project and every delivered file of
        # its objective (the bulk of a 0.4 s row on a 177,000-event room) for a state they
        # cannot change; and a row that, without them, differs from the row read with them.
        original, started, release = self.handler, asyncio.Event(), asyncio.Event()
        async def handler(agent, context, cwd):
            if context["job"]["job_phase"] == "work" and not release.is_set():
                started.set()
                await release.wait()
            return original(agent, context, cwd)
        self.fake.handler = handler
        created = await self.create()
        room = created["room"]["id"]
        await asyncio.wait_for(started.wait(), 30)   # Only bounds a failure.
        row, reads = await self.read_list(room)
        self.assertEqual((row["objective_status"], row["work_activity"]["state"]), ("running", "working"))
        self.assertEqual(reads, [])
        with patch.object(room_service, "_outcome_reads_files", lambda snapshot, active: True):
            full, reads = await self.read_list(room)
        self.assertEqual(reads, ["project", "deliveries"])
        self.assertEqual(row, full)
        release.set()
        await self.settle()
        row, reads = await self.read_list(room)
        self.assertNotIn(row["objective_status"], {"running", "paused", "needs_user", "checkpoint"})
        self.assertEqual(reads, ["project", "deliveries"])
        with patch.object(room_service, "_outcome_reads_files", lambda snapshot, active: True):
            self.assertEqual((await self.read_list(room))[0], row)


if __name__ == "__main__":
    unittest.main()
