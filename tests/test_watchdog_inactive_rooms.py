"""The 2.5 s watchdog does not keep re-reading rooms that cannot act."""
import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from local_agent_coordinator.room_service import RoomService


class WatchdogInactiveRoomTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()

        async def never(*args, **kwargs):
            raise AssertionError("the watchdog must not call a model")

        self.service = RoomService(root / "rooms.sqlite3", root / "workspaces", invoke=never, native_invoke=never)
        self.addAsyncCleanup(self.service.shutdown)
        self.active, _ = self.service.store.create_room("Fictional active room", "claude", str(uuid4()))
        self.archived, _ = self.service.store.create_room("Fictional archived room", "claude", str(uuid4()))
        with self.service.store._connection(write=True) as db:
            db.execute("UPDATE jobs SET status='completed' WHERE room_id IN (?,?)", (self.active, self.archived))
            db.execute("UPDATE rooms SET status='completed' WHERE id IN (?,?)", (self.active, self.archived))
        self.service.store.set_lifecycle(self.archived, "archive")

    async def test_an_archived_room_is_read_once_per_tick_and_still_gets_late_cleanup(self):
        # Catches: every tick reading each archived/removed room three times
        # (handoff, quota wait, auto continue all return early for it); with a
        # 22.5k-event archived room that alone kept the idle service at ~20% CPU.
        reads = []
        snapshot = self.service.store.snapshot

        def counted(room_id, **options):
            reads.append(room_id)
            return snapshot(room_id, **options)

        with patch.object(self.service.store, "snapshot", side_effect=counted), \
                patch.object(self.service, "_confirm_late_cleanup", wraps=self.service._confirm_late_cleanup) as late, \
                patch.object(self.service, "_schedule_auto_continue", wraps=self.service._schedule_auto_continue) as auto:
            self.service._auto_continues[self.archived] = "stale"
            await self.service.expire_tasks()
        self.assertEqual(reads.count(self.archived), 1)
        self.assertEqual(reads.count(self.active), 1)
        self.assertEqual({call.args[0] for call in late.call_args_list}, {self.active, self.archived})
        self.assertEqual({call.args[0] for call in auto.call_args_list}, {self.active})
        self.assertNotIn(self.archived, self.service._auto_continues)


    async def test_a_tick_never_copies_a_timeline_yet_still_ends_a_cut_off_call(self):
        # Catches the installed app on 2026-12-03: every 2 s tick copied the whole timeline of each
        # room, twice for the active one (139k events in the 九烛 room), so an idle service sat near
        # 100% CPU with GBs of short-lived objects. Late cleanup reads only the events it needs.
        room = self.active
        job = self.service.store.snapshot(room)["jobs"][0]["id"]
        with self.service.store._connection(write=True) as db:
            db.execute("UPDATE rooms SET mode='native_project' WHERE id=?", (room,))
            db.execute("UPDATE jobs SET status='interrupted',error='service_restarted' WHERE id=?", (job,))
            for index in range(300):
                self.service.store._event(db, room, "native_tool_activity", sender="claude", job_id=job, operation="run_command")
            self.service.store._event(db, room, "job_claimed", sender="claude", job_id=job, process_tracked=True)
            self.service.store._event(db, room, "native_process_started", sender="system", job_id=job, provider="claude", pid=424242)
        ended = []

        def end_orphaned(pid, created_at):
            ended.append(pid)
            return False  # Its process is gone.

        def no_timeline(*args, **kwargs):
            raise AssertionError("the watchdog copied a room timeline")

        with patch("local_agent_coordinator.room_store.RoomStore._timeline", side_effect=no_timeline), \
                patch("local_agent_coordinator.native_adapters.end_orphaned", side_effect=end_orphaned):
            await self.service.expire_tasks()
        self.assertEqual(ended, [424242])
        cleanup = [event for event in self.service.store.snapshot(room)["events"] if event["kind"] == "job_cleanup"]
        self.assertEqual([(event["job_id"], event.get("cleanup_confirmed")) for event in cleanup][-1:], [(job, True)])

    def _busy(self, room):
        """A second call of the room, waiting its turn: the room is in the middle of work."""
        job = str(uuid4())
        with self.service.store._connection(write=True) as db:
            db.execute("INSERT INTO jobs(id,room_id,provider,kind,status,text,created_at) VALUES (?,?,?,?,?,?,?)",
                       (job, room, "claude", "reply", "queued", "Fictional queued call", 1.0))
        return job

    async def test_a_room_in_the_middle_of_a_call_is_not_read_in_full(self):
        # Catches: the tick reading the whole snapshot of a working room (65 ms
        # for a real room of 1,700 calls, every 2 s for as long as it works:
        # most of what was left of a working service's CPU on 2026-12-11).
        self._busy(self.active)
        reads = []
        snapshot = self.service.store.snapshot

        def counted(room_id, **options):
            reads.append(room_id)
            return snapshot(room_id, **options)

        self.service._auto_continues[self.active] = "stale"
        with patch.object(self.service.store, "snapshot", side_effect=counted), \
                patch.object(self.service, "_schedule_quota_handoff") as handoff, \
                patch.object(self.service, "_schedule_auto_continue") as auto, \
                patch.object(self.service, "_confirm_late_cleanup", wraps=self.service._confirm_late_cleanup) as late:
            await self.service.expire_tasks()
        self.assertEqual(reads.count(self.active), 0)
        self.assertEqual(reads.count(self.archived), 1)
        self.assertEqual([call.args[0] for call in handoff.call_args_list], [])
        self.assertEqual([call.args[0] for call in auto.call_args_list], [])
        self.assertNotIn(self.active, self.service._auto_continues)
        self.assertEqual({call.args[0] for call in late.call_args_list}, {self.active, self.archived})

    async def test_what_the_watchdog_reads_of_a_room_is_what_its_snapshot_says(self):
        # Catches: the short read drifting from the snapshot it stands in for
        # (a different test of "busy", a team or objective read another way,
        # a call late cleanup can act on left out).
        store = self.service.store
        other = self.service.store.snapshot(self.active)["jobs"][0]["id"]
        with store._connection(write=True) as db:
            db.execute("UPDATE jobs SET status='interrupted',error='service_restarted' WHERE id=?", (other,))
        cancelled = self._busy(self.archived)
        with store._connection(write=True) as db:
            db.execute("UPDATE jobs SET status='cancelled' WHERE id=?", (cancelled,))
        queued = self._busy(self.active)
        seen = []
        for room in (self.active, self.archived):
            watch, snapshot = store.watch(room), store.snapshot(room, events=False)
            self.assertEqual(watch["room"], {key: snapshot["room"][key] for key in ("id", "status", "mode", "lifecycle_state")})
            self.assertEqual(watch["team"], snapshot["team"])
            self.assertEqual(watch["objective"], snapshot["objective"])
            self.assertEqual(watch["budget"]["deadline"], snapshot["budget"]["deadline"])
            self.assertEqual(watch["jobs"], [{key: job[key] for key in ("id", "provider", "status", "error")}
                                             for job in snapshot["jobs"] if job["status"] in {"unknown", "interrupted", "cancelled"}])
            seen.append((watch["busy"], [(job["id"], job["status"], job["error"]) for job in watch["jobs"]]))
        self.assertEqual(seen, [(True, [(other, "interrupted", "service_restarted")]), (False, [(cancelled, "cancelled", None)])])
        with store._connection(write=True) as db:
            db.execute("UPDATE jobs SET status='working' WHERE id=?", (queued,))
        self.assertIs(store.watch(self.active)["busy"], True)
        with store._connection(write=True) as db:
            db.execute("UPDATE jobs SET status='completed' WHERE id=?", (queued,))
        self.assertIs(store.watch(self.active)["busy"], False)
        # A run of the room's code counts as work exactly as a call does.
        for status, busy in (("queued", True), ("working", True), ("completed", False)):
            with store._connection(write=True) as db:
                db.execute("INSERT OR REPLACE INTO executions(id,room_id,revision,snapshot_sha256,status,created_at) "
                           "VALUES ('fixture-run',?,1,'0',?,1.0)", (self.active, status))
            snapshot = store.snapshot(self.active, events=False)
            self.assertIs(any(item["status"] in {"queued", "working"} for item in snapshot["jobs"] + snapshot["executions"]), busy)
            self.assertIs(store.watch(self.active)["busy"], busy)

    async def test_a_working_room_still_ends_a_cut_off_call_and_still_waits_for_quota(self):
        # Catches: the short read of a working room dropping what the full one
        # did for it: ending a call the last host was killed in, and starting
        # the wait when every partner is out of quota.
        room = self.active
        job = self.service.store.snapshot(room)["jobs"][0]["id"]
        with self.service.store._connection(write=True) as db:
            db.execute("UPDATE rooms SET mode='native_project' WHERE id=?", (room,))
            db.execute("UPDATE jobs SET status='interrupted',error='service_restarted' WHERE id=?", (job,))
            self.service.store._event(db, room, "job_claimed", sender="claude", job_id=job, process_tracked=True)
            self.service.store._event(db, room, "native_process_started", sender="system", job_id=job, provider="claude", pid=424242)
        self._busy(room)
        ended = []

        def end_orphaned(pid, created_at):
            ended.append(pid)
            return False  # Its process is gone.

        reads = []
        snapshot = self.service.store.snapshot

        def counted(room_id, **options):
            reads.append(room_id)
            return snapshot(room_id, **options)

        with patch.object(self.service.store, "snapshot", side_effect=counted), \
                patch.object(self.service.store, "list_rooms", return_value={"rooms": [{"id": room, "status": "running"}]}), \
                patch("local_agent_coordinator.native_adapters.end_orphaned", side_effect=end_orphaned):
            await self.service.expire_tasks()
            # Late cleanup wrote, so the room was read once before deciding whether to continue it.
            self.assertEqual(reads, [room])
            await self.service.expire_tasks()
            self.assertEqual(reads, [room])
        self.assertEqual(ended, [424242])
        cleanup = [event for event in self.service.store.snapshot(room)["events"] if event["kind"] == "job_cleanup"]
        self.assertEqual([(event["job_id"], event.get("cleanup_confirmed")) for event in cleanup][-1:], [(job, True)])
        waits, autos = [], []
        with patch.object(self.service, "_quota_wait_applies", return_value=True), \
                patch.object(self.service, "_schedule_quota_wait", side_effect=lambda room_id, given: waits.append((room_id, len(given["members"])))), \
                patch.object(self.service, "_schedule_auto_continue", side_effect=lambda room_id, given: autos.append(room_id)):
            await self.service.expire_tasks()
        self.assertEqual(waits, [(self.active, 2)])  # Given the whole room: both its members.
        self.assertEqual(autos, [self.active])

    async def test_a_step_that_writes_makes_the_next_step_read_the_room_again(self):
        # Catches: the one read of a tick (2026-12-11: three reads a room every
        # 2 s were most of a working service's 20% CPU) being handed on after a
        # step changed the room, so auto continue would decide from stale state.
        reads, seen = [], []
        snapshot = self.service.store.snapshot

        def counted(room_id, **options):
            reads.append(room_id)
            return snapshot(room_id, **options)

        def late_cleanup_writes(room_id, _snapshot):
            if room_id == self.active:
                with self.service.store._connection(write=True) as db:
                    self.service.store._event(db, room_id, "warning", sender="system", code="fixture", text="late")
                    db.execute("UPDATE rooms SET status='interrupted' WHERE id=?", (room_id,))

        with patch.object(self.service.store, "snapshot", side_effect=counted), \
                patch.object(self.service, "_confirm_late_cleanup", side_effect=late_cleanup_writes), \
                patch.object(self.service, "_schedule_auto_continue",
                             side_effect=lambda room_id, given: seen.append((room_id, given["room"]["status"]))):
            await self.service.expire_tasks()
        self.assertEqual(reads.count(self.active), 2)
        self.assertEqual(seen, [(self.active, "interrupted")])

    async def test_only_a_transaction_that_changed_something_counts_as_a_write(self):
        # Catches: the tick's own empty write transactions (held messages, clean
        # stop) counting as writes, which would make every tick read three times again;
        # and a real change not counting, which would hand on a stale room.
        store = self.service.store
        before = store.write_generation
        with store._connection() as db:
            db.execute("SELECT 1").fetchone()
        with store._connection(write=True) as db:
            db.execute("UPDATE rooms SET status='completed' WHERE id='no such room'")
        self.assertEqual(store.write_generation, before)
        with self.assertRaises(RuntimeError):
            with store._connection(write=True) as db:
                db.execute("UPDATE rooms SET status='failed' WHERE id=?", (self.active,))
                raise RuntimeError("rolled back")
        self.assertEqual(store.write_generation, before)
        with store._connection(write=True) as db:
            db.execute("UPDATE rooms SET status='completed' WHERE id=?", (self.active,))
        self.assertEqual(store.write_generation, before + 1)

    async def test_held_messages_are_searched_for_once_and_a_later_one_is_still_delivered(self):
        # Catches: each tick parsing every message a room ever held to look for
        # one kept while stopped (a fifth of a working service's CPU on a real
        # room, 2026-12-11); and the fix skipping a message held afterwards.
        store, room = self.service.store, self.active
        running = {"id": "fixture-objective", "status": "running", "continuation_json": "{}"}
        with store._connection(write=True) as db:
            for index in range(5):
                store._event(db, room, "message", sender="user", recipient="all", text=f"earlier {index}", job_id=None)
        with patch.object(store._team.objectives, "current", return_value=running):
            self.assertEqual(store.deliver_held_messages(room), [])
            # An already searched event is never read again: events are only added.
            with store._connection(write=True) as db:
                old = db.execute("SELECT seq,value_json FROM events WHERE room_id=? AND "
                                 "json_extract(value_json,'$.text')='earlier 0'", (room,)).fetchone()
                db.execute("UPDATE events SET value_json=json_set(value_json,'$.held',json('true')) WHERE seq=?", (old["seq"],))
            self.assertEqual(store.deliver_held_messages(room), [])
            self.assertTrue(store.hold_user_message(room, "kept while stopped", "all", str(uuid4()), "stopped"))
            delivered = store.deliver_held_messages(room)
            self.assertEqual(len(delivered), 1)
            self.assertGreater(delivered[0], old["seq"])
            self.assertEqual(store.deliver_held_messages(room), [])
        marks = [event for event in store.snapshot(room)["events"] if event["kind"] == "held_messages_delivered"]
        self.assertEqual([event["message_seqs"] for event in marks], [delivered])


if __name__ == "__main__":
    unittest.main()
