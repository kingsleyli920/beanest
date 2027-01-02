"""A display read that must be computed afresh is computed on a thread while the
loop answers other requests; a read after a request that acted shows what it
did; reads arriving together compute once; the window's own requests that
change nothing a room shows leave the kept reads alone; a service stopping
neither waits for a computation nor keeps what it finds.

Synthetic rooms on a real SQLite store, and a real loopback server; no provider calls."""
import asyncio
import http.client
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
from local_agent_coordinator.room_server import create_room_server
from local_agent_coordinator.room_service import RoomError, RoomService
from test_display_read_refresh import GOAL, DisplayFixture
from test_room_service import FakeInvoke
from wait_support import poll, poll_async, within


class DisplayReadOffLoopTests(DisplayFixture, unittest.IsolatedAsyncioTestCase):
    def count_waits(self):
        """How many times a read has started waiting for a computation on a thread."""
        waits, wait = [], self.service._display_wait
        async def counted(flight, trace, **options):
            waits.append(options.get("settled", False))
            return await wait(flight, trace, **options)
        self.service._display_wait = counted
        return waits

    async def test_a_slow_computation_leaves_the_loop_free_to_answer_other_requests(self):
        # Catches the stall this change removes: a room's state, or a list row, computed
        # afresh (after something was recorded or a request acted) on the one loop every
        # request shares, so while one long room computed, no other request was answered.
        # Here the computation of one room cannot end until another request has been
        # answered; on the loop it could never be.
        slow, other = await self.room(), await self.room()
        self.computed.clear()
        for read in ("state", "list"):
            with self.subTest(read=read):
                self.service.display_changed()
                gate = self.hold(slow)
                reading = asyncio.create_task(self.service.read_room_state(slow) if read == "state" else self.listed())
                await self.reached(slow)
                self.assertEqual((await within(self.service.read_room_state(other), 5))["room"]["id"], other)
                self.assertTrue((await within(self.service.read_room_events(slow, limit=5), 5))["events"])
                self.assertFalse(reading.done())
                gate.set()
                result = await within(reading, 5)
                self.assertEqual(result["room"]["id"] if read == "state" else result[slow]["id"], slow)
                del self.gates[slow]
        self.assertEqual([room for room, here in self.computed if here], [])

    async def test_reads_arriving_together_compute_once(self):
        # Catches: three polls of the same room (two windows, a state read and a retry)
        # arriving while it computes each computing it again, three times the work.
        room = await self.room()
        self.computed.clear()
        gate = self.hold(room)
        waits = self.count_waits()
        with patch.object(room_service, "_SLOW_READ_SECONDS", 0):
            reads = [asyncio.create_task(self.service.read_room_state(room)) for _ in range(3)]
            await self.reached(room)
            await poll_async(lambda: len(waits) == 3, timeout=5, describe=lambda _: f"waiting: {waits}")
            gate.set()
            states = [await within(read, 5) for read in reads]
        self.assertEqual(states[1:], states[:1] * 2)
        self.assertEqual(self.computed, [(room, False)])
        self.assertEqual(waits, [False, False, False])
        notes = sorted(line["display"]["read"] for line in self.lines() if line["read"] == "state")
        self.assertEqual(notes, ["computed", "joined", "joined"])

    async def test_a_read_after_a_request_acted_shows_what_it_did_although_a_computation_had_begun(self):
        # Catches: a computation that read the room before a request acted being kept after
        # it, or being shared with a read that arrived after it; the user's own action would
        # then not show on the next poll. "after" is what the action changed that no record
        # tells of.
        room = await self.room()
        self.outcome[0] = "before"
        self.service.display_changed()
        gate = self.hold(room)
        first = asyncio.create_task(self.listed())
        await self.reached(room)
        self.service.display_changed()     # a request acting: before it acts,
        self.outcome[0] = "after"
        self.service.display_changed()     # and after
        gate.set()
        self.assertEqual((await within(first, 5))[room]["outcome_state"], "before")   # it asked before the action
        self.computed.clear()
        with patch.object(room_service, "_SLOW_READ_SECONDS", 0):
            self.assertEqual((await self.listed())[room]["outcome_state"], "after")
            self.assertEqual(self.why(room), ("computed", "cleared"))
        self.assertEqual(self.computed, [(room, False)])

    async def test_a_read_after_a_request_acted_waits_for_a_computation_begun_before_it_and_computes_afresh(self):
        # Catches: a read that arrives while an older computation of the same room runs
        # sharing that computation's answer, which predates a request that acted (the epoch).
        room = await self.room()
        self.outcome[0] = "before"
        self.service.display_changed()
        gate = self.hold(room)
        waits = self.count_waits()
        first = asyncio.create_task(self.service.read_room_state(room))
        await self.reached(room)
        self.outcome[0] = "after"
        self.service.display_changed()
        second = asyncio.create_task(self.service.read_room_state(room))
        await poll_async(lambda: True in waits, timeout=5, describe=lambda _: f"waiting: {waits}")
        self.assertFalse(first.done() or second.done())
        gate.set()
        self.assertEqual((await within(first, 5))["collaboration"]["outcome"]["state"], "before")
        self.assertEqual((await within(second, 5))["collaboration"]["outcome"]["state"], "after")
        self.assertEqual(waits, [False, True, False])  # second: let the first end, then its own

    async def test_with_nothing_kept_a_read_after_something_was_recorded_shares_the_running_computation(self):
        # Catches the first read after a start waiting for two computations: with no older value to
        # show meanwhile, it let the running one end and then computed its own, 19-32 s each on a
        # loaded machine (2027-01-01), while the window said "this read timed out". Sharing shows
        # what was recorded a poll later; what a request did is never shared (the case above).
        room = await self.room()
        self.outcome[0] = "before"
        self.service.display_changed()
        gate = self.hold(room)
        waits = self.count_waits()
        first = asyncio.create_task(self.service.read_room_state(room))
        await self.reached(room)
        self.outcome[0] = "after"
        self.record(room, "warning", sender="system", code="fictional_test_warning")
        second = asyncio.create_task(self.service.read_room_state(room))
        await poll_async(lambda: len(waits) == 2, timeout=5, describe=lambda _: f"waiting: {waits}")
        gate.set()
        self.assertEqual((await within(first, 5))["collaboration"]["outcome"]["state"], "before")
        self.assertEqual((await within(second, 5))["collaboration"]["outcome"]["state"], "before")
        self.assertEqual(waits, [False, False])  # one computation, both waiting for it
        self.assertEqual(self.service._display_flights, {})

    async def test_a_computation_that_failed_while_the_room_moved_is_computed_again_in_place(self):
        # Catches: a computation on a thread that read the room halfway through a change on
        # the loop (two of its reads disagreeing) failing the poll, where the loop, which
        # nothing moves under, would have answered.
        room = await self.room()
        self.computed.clear()
        self.service.display_changed()
        gate = self.hold(room)
        reading = asyncio.create_task(self.service.read_room_state(room))
        await self.reached(room)
        job_roles = self.service.store.job_roles
        def torn(room_id):
            if threading.current_thread() is not self.answering:
                raise KeyError("a job the snapshot had is gone")
            return job_roles(room_id)
        with patch.object(self.service.store, "job_roles", torn):
            self.record(room, "warning", sender="system", code="fictional_test_warning")
            gate.set()
            state = await within(reading, 5)
        self.assertEqual(state["room"]["id"], room)
        self.assertEqual(self.computed, [(room, False), (room, True)])
        # The same failure while nothing moved is the read's own error.
        self.service.display_changed()
        gate = self.hold(room)
        reading = asyncio.create_task(self.service.read_room_state(room))
        await self.reached(room)
        with patch.object(self.service.store, "job_roles", torn):
            gate.set()
            with self.assertRaises(KeyError):
                await within(reading, 5)

    async def test_a_row_whose_room_was_removed_while_the_list_waited_is_left_out(self):
        # Catches: a room removed while the list waited for another row's computation failing
        # the whole list, which the loop computing every row at once never let happen.
        first, second = await self.room(), await self.room()
        snapshot = self.service._snapshot
        def removed(room_id, **kwargs):
            if room_id == second:
                raise RoomError("room_not_found")
            return snapshot(room_id, **kwargs)
        self.service._snapshot = removed
        self.service.display_changed()
        listed = await self.listed()
        self.assertEqual(list(listed), [first])

    async def test_what_a_computation_finds_after_partners_were_read_again_is_kept_as_already_expired(self):
        # Catches: a row computed before the window read partners' availability again being
        # kept as fresh for up to 30 s, so a partner's new quota state did not show on the
        # polls after the refresh.
        room = await self.room()
        self.service.display_changed()
        gate = self.hold(room)
        first = asyncio.create_task(self.listed())
        await self.reached(room)
        self.service.display_expired()     # what the window's availability refresh does
        gate.set()
        await within(first, 5)
        del self.gates[room]
        with patch.object(room_service, "_SLOW_READ_SECONDS", 0):
            await self.listed()
            self.assertEqual(self.rows()[room[:8]], {"read": "stale"})
            await self.refreshed()
            await self.listed()
            self.assertEqual(self.rows()[room[:8]], {"read": "reused"})

    async def test_a_waiting_read_does_not_queue_behind_background_refreshes(self):
        # Catches: a read that must wait for a row (past the stale bound) left waiting until
        # every other room's background refresh, which take turns, had its turn.
        self.assertEqual(room_service._DISPLAY_REFRESHES_AT_ONCE, 1)
        held, waiting = await self.room(), await self.room()
        await self.listed()
        gate = self.hold(held)
        self.expire(held)
        await self.listed()                 # its refresh takes the one turn, and is held there
        await self.reached(held)
        self.expire(waiting)
        await self.listed()                 # this one's refresh waits for the turn
        self.expire(waiting, past=31)
        with patch.object(room_service, "_SLOW_READ_SECONDS", 0):
            await within(self.listed(), 5)
            self.assertEqual(self.why(waiting), ("joined", "expired"))
            self.assertEqual(self.rows()[held[:8]], {"read": "stale"})
        self.assertIn(("listed", held), self.service._display_flights)
        gate.set()

    async def test_a_service_stopping_neither_waits_for_a_computation_nor_keeps_it(self):
        # Catches: shutdown held up by a display read still computing on its thread, a reader
        # left waiting for it, what it finds kept after the service stopped, or its outcome
        # raised where nobody asked (the loop's exception handler, the thread's excepthook).
        loop = asyncio.get_running_loop()
        reported, hooked = [], []
        loop.set_exception_handler(lambda _, context: reported.append(context.get("message")))
        hook = threading.excepthook
        threading.excepthook = lambda arguments: hooked.append(arguments.exc_type)
        self.addCleanup(setattr, threading, "excepthook", hook)
        await self.room()
        gate, entered, finished = threading.Event(), threading.Event(), threading.Event()
        def compute(trace):
            entered.set()
            gate.wait(10)
            finished.set()
            return {"fictional": "value"}
        reading = asyncio.create_task(self.service._display_read("listed", "fictional-room", compute, min_cost=0))
        self.assertTrue(await within(asyncio.to_thread(entered.wait, 5), 6))
        await within(self.service.shutdown(), 5)
        self.assertFalse(finished.is_set(), "shutdown waited for the computation")
        with self.assertRaises(RoomError) as caught:
            await within(reading, 5)
        self.assertEqual(caught.exception.code, "service_stopping")
        gate.set()
        self.assertTrue(await within(asyncio.to_thread(finished.wait, 5), 6))
        await asyncio.sleep(0.05)   # a window for anything to be kept or raised; nothing must be
        self.assertEqual(self.service._display_reads, {})
        self.assertEqual((reported, hooked), ([], []))


    async def test_a_refresh_waiting_for_its_turn_when_the_service_stops_ends_without_computing(self):
        # Catches: a background refresh asleep waiting for its turn left asleep at shutdown,
        # a thread that ends only when the refresh before it does (or never), or one that
        # wakes and computes a room after the service stopped.
        held, waiting = await self.room(), await self.room()
        await self.listed()
        gate = self.hold(held)
        self.expire(held)
        await self.listed()
        await self.reached(held)
        self.expire(waiting)
        await self.listed()                 # this one's refresh now waits for the turn
        self.computed.clear()
        def refreshing():
            return sum(thread.name == "display-listed" and thread.is_alive() for thread in threading.enumerate())
        self.assertEqual(refreshing(), 2)
        await self.service.shutdown()
        await poll_async(refreshing, lambda count: count == 1, timeout=5,
                         describe=lambda count: f"{count} refreshes still running")
        gate.set()
        await poll_async(refreshing, lambda count: count == 0, timeout=5)
        self.assertEqual(self.computed, [])

class SharedStateTests(DisplayFixture, unittest.IsolatedAsyncioTestCase):
    """What a display read on a thread and an action on the loop both touch."""

    async def test_an_older_read_never_replaces_the_stop_kind_a_newer_one_judged(self):
        # Catches: a room state computed on a thread, begun before an action's own read of
        # the room, writing its stop kind after the action's, and the room list then showing
        # the older one ("about to continue") the room page had already dropped.
        room = await self.room()
        gate, entered = threading.Event(), threading.Event()
        def judge(snapshot, continuation):
            if threading.current_thread() is self.answering:
                return "newer"
            entered.set()
            gate.wait(10)
            return "older"
        self.service._stop_kind = judge
        self.service.display_changed()
        older = asyncio.create_task(self.service.read_room_state(room))
        self.assertTrue(await within(asyncio.to_thread(entered.wait, 5), 6))
        self.service._snapshot(room)     # the action's read, begun after the thread's
        self.assertEqual(self.service._stop_kinds[room][1], "newer")
        gate.set()
        await within(older, 5)
        self.assertEqual(self.service._stop_kinds[room][1], "newer")
        # A read begun after these judges anew.
        del self.service._stop_kind
        self.service._snapshot(room)
        self.assertNotEqual(self.service._stop_kinds[room][1], "newer")

    async def test_a_project_opened_on_two_threads_at_once_is_one_workspace(self):
        # Catches: a display read on a thread and an action on the loop each opening the
        # room's workspace and keeping their own, so two objects hold one room's files and
        # the one an action edits is not the one later reads use.
        room = await self.room()
        self.service._projects.pop(room, None)
        second_began, first_returned = threading.Event(), threading.Event()
        opened = itertools.count()
        class Slow:
            def __init__(self, *args, **kwargs):
                self.order = next(opened)
                if self.order == 0:     # both have looked and found none open
                    second_began.wait(5)
                else:
                    second_began.set()
                    first_returned.wait(5)
        def open_project():
            workspace = self.service._project(room)
            if workspace.order == 0:
                first_returned.set()
            return workspace
        with patch.object(room_service, "ProjectWorkspace", Slow), patch.object(room_service, "FolderWorkspace", Slow):
            workspaces = await within(asyncio.gather(asyncio.to_thread(open_project), asyncio.to_thread(open_project)), 10)
        self.assertEqual(next(opened), 2)
        self.assertIs(workspaces[0], workspaces[1])
        self.assertIs(self.service._projects[room], workspaces[0])

    async def test_workers_changing_while_a_thread_reads_them_fail_nothing(self):
        # Catches: a display read on a thread walking the service's workers while the loop
        # starts one ("dictionary changed size during iteration").
        room = await self.room()
        snapshot = {"room": {"id": room, "mode": "native_project", "lifecycle_state": "active"},
                    "objective": {"status": "stopped"}, "team": {"phase": "stopped"}, "jobs": [], "executions": []}
        service = self.service
        class Started:
            def done(self):
                service._workers[(str(uuid4()), "codex")] = Started()   # the loop starting another
                return True
        service._workers[(room, "claude")] = Started()
        try:
            with patch.object(service.store, "native_recovery_requirements", lambda *args, **kwargs: {"unconfirmed_restart": None}):
                self.assertFalse(await asyncio.to_thread(service._generic_restart_available, snapshot))
        finally:
            service._workers.clear()

    async def test_a_display_audit_never_replaces_an_entry_written_since_it_read_one(self):
        # Catches: a poll's recovery audit on a thread ending after an action's own audit and
        # putting its older outcome back over the action's.
        room = await self.room()
        read, action = ("key", 1, (None, "older"), "records", 0, 30, 1), ("key", 2, (None, "action"), "records", 0, 30, 2)
        self.service._recovery_displays[room] = action
        self.service._recovery_keep(room, read, ("key", 3, (None, "poll"), "records", 0, 30, 3))
        self.assertIs(self.service._recovery_displays[room], action)
        self.service._recovery_keep(room, action, ("key", 3, (None, "poll"), "records", 0, 30, 3))
        self.assertEqual(self.service._recovery_displays[room][2], (None, "poll"))
        # A poll that read the room before an action walked it, and its entry after, kept what
        # it found: the action, walking the same records again, audits rather than taking that
        # poll's outcome (from older records) for its own.
        self.service._actions.add(room)
        self.addCleanup(self.service._actions.discard, room)
        self.service._action_audits[room] = "walked"
        self.addCleanup(self.service._action_audits.pop, room, None)
        calls = []
        self.service._recovery_display_key = lambda *args, trees=True: "walked" if not trees else "key"
        self.addCleanup(delattr, self.service, "_recovery_display_key")
        outcome = self.service._recovery_display({"room": {"id": room}}, {}, "recovery",
                                                 lambda snapshot: calls.append(1) or "audited", reuse=False)
        self.assertEqual((outcome, calls), (("audited", None), [1]))

    async def test_a_quota_reset_once_set_is_not_replaced_by_a_read_that_began_before_it(self):
        # Catches: a display read on a thread and the quota wait on the loop asking at once
        # whether a refused partner can work again, the read replacing the "usage read full"
        # the wait had just set with a later reset, so the partner was held an hour longer.
        service, since = self.service, 1000.0
        key = ("claude", since)
        class Window(dict):
            def get(self, name, default=None):
                if name == "resets_at":
                    service._refusal_resets[key] = since   # the other thread, meanwhile
                return super().get(name, default)
            def __getitem__(self, name):
                return super().__getitem__(name)
        profile = {"availability": {"state": "unknown"},
                   "account": {"quota": {"stale": False, "checked_at": since + 10,
                                         "windows": [Window(used_percent=10, resets_at=since + 3000)]}}}
        class Partners:
            def get(self, provider):
                return profile
        manager, clock = service.partner_manager, service.clock
        service.partner_manager, service.clock = Partners(), lambda: since + 20
        try:
            self.assertTrue(service._quota_returned(["claude"], {"claude": since}))
        finally:
            service.partner_manager, service.clock = manager, clock
        self.assertEqual(service._refusal_resets[key], since)


class WindowRequestsHTTPTests(unittest.TestCase):
    """The window's own requests through a real loopback server and service."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.service = RoomService(self.root / "rooms.sqlite3", self.root / "workspaces", invoke=FakeInvoke())
        self.server = create_room_server(self.service, port=0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()
        self.outcome = ["before"]
        self.on_loop = []   # display computations made on the thread that answers every request
        self.window = True  # whether the requests now sent are the window's own reads and refreshes
        view = room_service.collaboration_view
        def shown(snapshot, *args, **kwargs):
            if self.window and threading.current_thread() is self.server.runner.thread:
                self.on_loop.append(snapshot["room"]["id"])
            result = view(snapshot, *args, **kwargs)
            result["outcome"]["state"] = self.outcome[0]
            return result
        for patcher in (patch.object(room_service, "_LISTED_REUSE_MIN_COST", 0),
                        patch.object(room_service, "_SLOW_READ_SECONDS", 0),
                        patch.object(room_service, "collaboration_view", shown)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(3)
        self.server.server_close()
        self.assertIsNone(self.server.runner.shutdown_error)
        self.temp.cleanup()

    def request(self, method, path, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"X-LAC-Token": self.server.token}
        payload = json.dumps(body).encode() if body is not None else None
        if payload is not None:
            headers["Content-Type"] = "application/json"
        try:
            connection.request(method, path, body=payload, headers=headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def rooms(self):
        status, body = self.request("GET", "/api/rooms")
        self.assertEqual(status, 200)
        lines = [json.loads(line) for line in (self.root / "slow-reads.jsonl").read_text().splitlines()]
        rows = [line for line in lines if line["read"] == "list"][-1]["rows"]
        return {room["id"]: room["outcome_state"] for room in body["rooms"]}, {key: row["read"] for key, row in rows.items()}

    def settled(self):
        poll(lambda: not self.service._display_flights and not any(
            not task.done() for task in list(self.service._workers.values())), timeout=10)

    def test_the_windows_own_requests_compute_nothing_on_the_loop_and_a_users_action_shows_at_once(self):
        # Catches the other all-room stall of 2026-12-14: the window's availability refresh,
        # sent by itself every 60 s, dropping every kept read as a request that acted does,
        # so the next list poll computed every room on the loop. Also catches the opposite
        # mistake: a request the user made no longer showing on the next poll.
        rooms = []
        self.window = False     # the user's own requests read the room on the loop, as every action does
        for _ in range(2):
            status, created = self.request("POST", "/api/rooms?response=ack", {
                "goal": GOAL, "target": "claude", "request_id": str(uuid4()),
                "participants": ["claude", "codex"], "collaboration": True})
            self.assertEqual(status, 200, created)
            rooms.append(created["room_id"])
        self.settled()
        self.window = True
        self.rooms()
        self.settled()
        shown, rows = self.rooms()
        self.assertEqual(set(rows.values()), {"reused"})
        # A partner's availability moved: the refresh answers, the next poll shows what it had
        # and refreshes each row on a thread, and the poll after shows what they found.
        self.outcome[0] = "quota"
        self.assertEqual(self.request("POST", "/api/availability/refresh", {})[0], 200)
        shown, rows = self.rooms()
        self.assertEqual((set(shown.values()), set(rows.values())), ({"before"}, {"stale"}))
        self.settled()
        shown, rows = self.rooms()
        self.assertEqual((set(shown.values()), set(rows.values())), ({"quota"}, {"reused"}))
        # A media link and a check that a message arrived change nothing a room shows.
        self.outcome[0] = "unseen"
        media = f"/api/rooms/{rooms[0]}/media/{'0' * 64}/access"
        self.assertEqual(self.request("POST", media, {"sha256": "0" * 64}), (404, {"error": "media_not_found"}))
        receipt = {"text": "A fictional question", "target": "all", "request_id": str(uuid4())}
        self.assertEqual(self.request("POST", f"/api/rooms/{rooms[0]}/messages/receipt", receipt),
                         (404, {"error": "message_request_not_found"}))
        shown, rows = self.rooms()
        self.assertEqual((set(shown.values()), set(rows.values())), ({"quota"}, {"reused"}))
        # The user archives a room: the next poll shows every room as it is now.
        self.outcome[0] = "acted"
        self.window = False
        self.assertEqual(self.request("POST", f"/api/rooms/{rooms[1]}/lifecycle", {"action": "archive"})[0], 200)
        self.window = True
        shown, rows = self.rooms()
        self.assertEqual((sorted(shown), set(shown.values()), set(rows.values())), (sorted(rooms), {"acted"}, {"computed"}))
        self.assertEqual(self.on_loop, [])


if __name__ == "__main__":
    unittest.main()
