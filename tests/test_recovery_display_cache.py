"""Idle polls reuse the private-tree recovery audit; actions never do."""
import asyncio
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_native_room_service as native
import test_native_unconfirmed_restart as unconfirmed
from local_agent_coordinator import native_workspace
from local_agent_coordinator.room_store import RoomError, RoomStore


class RecoveryDisplayCacheTests(unittest.IsolatedAsyncioTestCase):
    # Borrow the fixture only; inheriting would rerun every native room test.
    asyncTearDown = native.NativeRoomServiceTests.asyncTearDown
    settle = native.NativeRoomServiceTests.settle
    handler = native.NativeRoomServiceTests.handler
    create = native.NativeRoomServiceTests.create
    fail_once = unconfirmed.UnconfirmedRestartTests.fail_once
    record_work = unconfirmed.UnconfirmedRestartTests.record_work

    async def asyncSetUp(self):
        await native.NativeRoomServiceTests.asyncSetUp(self)
        # A tracked file in a subfolder that no task names: only a per-file
        # stat sees an in-place edit to it, no folder or task path changes.
        (self.source / "lib").mkdir()
        (self.source / "lib" / "extra.py").write_text("EXTRA = 1\n")
        self.registration = await self.service.register_project("Example with lib", str(self.source), selection_kind="folder")

    async def stopped_room(self):
        """A room stopped by an unconfirmed work call, offering recover-native."""
        self.fail_once("work", "native_no_progress", "failed")
        self.record_work()
        created = await self.create()
        await self.settle()
        room_id = created["room"]["id"]
        self.audits = []
        audit = self.service._audit_native_recovery
        def counted(*args, **kwargs):
            self.audits.append(kwargs)
            return audit(*args, **kwargs)
        self.service._audit_native_recovery = counted
        return room_id

    def bystander_file(self, room_id, name="main.py"):
        """A tracked file in the private tree of the member that was not working:
        no unfinished task of that member authorizes changing it."""
        snapshot = self.service.store.snapshot(room_id)
        worker = next(job["provider"] for job in snapshot["jobs"] if job["status"] in {"unknown", "failed"})
        other = next(member["id"] for member in snapshot["members"] if member["id"] != worker)
        state = self.service.store.native_workspace(room_id, other)
        self.assertIsNotNone(state, "both members planned, so both have private trees")
        return Path(state["project"]) / name

    async def test_idle_polls_reuse_one_audit(self):
        # Catches: every 3-second poll re-walking each private tree to show
        # can_recover_native, which kept an idle desktop service at 25-45% CPU.
        room_id = await self.stopped_room()
        first = await self.service.read_room(room_id)
        state = await self.service.read_room_state(room_id)
        again = await self.service.read_room(room_id)
        self.assertEqual(len(self.audits), 1)
        for snapshot in (first, state, again):
            self.assertIs(snapshot["current_run"]["can_recover_native"], True)
            self.assertEqual(snapshot["current_run"]["native_recovery_kind"], "unconfirmed_restart")

    async def heartbeat_during(self, read):
        """How many 10 ms ticks another coroutine got while `read` ran, and how long it ran."""
        ticks, done = [0], asyncio.Event()

        async def beat():
            while not done.is_set():
                ticks[0] += 1
                await asyncio.sleep(0.01)

        beating = asyncio.create_task(beat())
        await asyncio.sleep(0)
        started = time.monotonic()
        try:
            result = await read()
        finally:
            done.set()
            await beating
        return result, ticks[0], time.monotonic() - started

    async def test_a_poll_never_holds_the_event_loop_while_the_private_trees_are_audited(self):
        # Catches the real 九烛 room on 2026-12-01: once stopped, every poll whose cached audit had
        # expired read all nine private trees (31 s) on the one loop every request shares, so the
        # whole app froze, the composer stayed locked and a "继续" took 85 s to be confirmed.
        room_id = await self.stopped_room()
        audit = self.service._audit_native_recovery

        def slow(*args, **kwargs):
            time.sleep(0.6)  # A large tree, in miniature.
            return audit(*args, **kwargs)

        self.service._audit_native_recovery = slow
        for read in (lambda: self.service.read_room(room_id), lambda: self.service.read_room_state(room_id)):
            self.service._recovery_displays.clear()
            snapshot, ticks, took = await self.heartbeat_during(read)
            self.assertGreaterEqual(took, 0.6)
            self.assertGreater(ticks, 20, "other requests keep being served while the audit runs")
            self.assertIs(snapshot["current_run"]["can_recover_native"], True, "the poll still shows the audited answer")

    async def test_the_audit_reads_every_private_tree_at_once(self):
        # Catches the same room: nine private trees of a large Godot project were read one after
        # another, 2-6 s each. All at once it took 4.6 s instead of 31 s on the real trees.
        room_id = await self.stopped_room()
        collect, reads = native_workspace.collect_changes, []

        def slow(*args, **kwargs):
            reads.append(threading.current_thread().name)
            time.sleep(0.5)
            return collect(*args, **kwargs)

        snapshot = self.service._snapshot(room_id)
        trees = [member for member in snapshot["members"] if self.service.store.native_workspace(room_id, member["id"])]
        self.assertGreaterEqual(len(trees), 2)
        with patch.object(native_workspace, "collect_changes", side_effect=slow):
            started = time.monotonic()
            self.service._audit_native_recovery(snapshot)
            took = time.monotonic() - started
        self.assertEqual(len(reads), len(trees))
        self.assertLess(took, 0.5 * len(trees) - 0.2, "the trees are read together, not one after another")

    async def test_a_tree_that_cannot_be_read_is_judged_where_the_sequential_read_judged_it(self):
        # The parallel read keeps each tree's outcome: a tree whose read fails still refuses the
        # audit with the same code, and the other trees' reads do not hide it.
        room_id = await self.stopped_room()
        snapshot = self.service._snapshot(room_id)
        failing = next(member["id"] for member in snapshot["members"] if self.service.store.native_workspace(room_id, member["id"]))
        failing_project = self.service.store.native_workspace(room_id, failing)["project"]
        collect = native_workspace.collect_changes

        def broken(project, *args, **kwargs):
            if project == failing_project:
                raise native_workspace.NativeWorkspaceError("invalid_native_file")
            return collect(project, *args, **kwargs)

        with patch.object(native_workspace, "collect_changes", side_effect=broken), \
                patch.object(self.service.store, "native_recovery_requirements",
                             side_effect=lambda *a, **k: {**RoomStore.native_recovery_requirements(self.service.store, *a, **k),
                                                          "unconfirmed_restart": None}):
            with self.assertRaises(RoomError) as raised:
                self.service._audit_native_recovery(snapshot)
        self.assertEqual(raised.exception.code, "native_recovery_unpublished_changes")

    async def test_new_room_event_reaudits(self):
        # Catches: a key blind to the room's records, so a poll keeps showing a
        # verdict reached before newer events were written.
        room_id = await self.stopped_room()
        await self.service.read_room(room_id)
        with self.service.store._connection(write=True) as db:
            self.service.store._event(db, room_id, "warning", sender="system", code="fictional_test_warning")
        await self.service.read_room(room_id)
        self.assertEqual(len(self.audits), 2)

    async def test_in_place_edit_of_a_private_file_reaudits_at_once(self):
        # Catches: a key that only watches folders or stored state, so a
        # same-size in-place edit (no folder change) under Full Access keeps
        # the old "recoverable" verdict on screen.
        room_id = await self.stopped_room()
        self.assertIs((await self.service.read_room(room_id))["current_run"]["can_recover_native"], True)
        path = self.bystander_file(room_id, "lib/extra.py")
        self.assertEqual(path.read_text(), "EXTRA = 1\n")
        folder = path.parent.stat().st_mtime_ns
        path.write_text("EXTRA = 3\n")
        self.assertEqual(path.parent.stat().st_mtime_ns, folder, "a same-size in-place edit leaves the folder alone")
        run = (await self.service.read_room(room_id))["current_run"]
        self.assertEqual(len(self.audits), 2)
        # The edit is a fact for the next run, never a reason to refuse it.
        self.assertIs(run["can_recover_native"], True)

    async def test_cached_audit_expires(self):
        # Catches: a cache that never expires, so changes the key cannot see
        # (a new file inside an unlisted folder, an outside receipt) never show.
        room_id = await self.stopped_room()
        now = [self.service.clock()]
        self.service.clock = lambda: now[0]
        await self.service.read_room(room_id)
        now[0] += 29
        await self.service.read_room(room_id)
        self.assertEqual(len(self.audits), 1)
        now[0] += 2
        await self.service.read_room(room_id)
        self.assertEqual(len(self.audits), 2)

    async def stale_cache(self):
        """A poll cached "recoverable"; then the tree changed in a way the key
        misses (simulated by freezing the key), so polls still say recoverable."""
        room_id = await self.stopped_room()
        self.service._recovery_display_key = lambda *args: "frozen"
        run = (await self.service.read_room(room_id))["current_run"]
        self.assertIs(run["can_recover_native"], True)
        self.bystander_file(room_id).write_text("VALUE = 3\n")
        stale = (await self.service.read_room(room_id))["current_run"]
        self.assertIs(stale["can_recover_native"], True, "the frozen key makes the poll reuse the old verdict")
        self.assertEqual(len(self.audits), 1)
        return room_id, run

    def reported_changes(self, room_id):
        return [event["unowned_private_changes"] for event in self.service.store.snapshot(room_id)["events"]
                if event["kind"] == "native_unconfirmed_calls_abandoned"]

    async def test_recover_native_audits_afresh_despite_a_stale_cache(self):
        # Catches: recover-native acting on the cached poll verdict. What the
        # new run is told must come from the private trees as they are now,
        # including an edit made after the poll cached its audit.
        room_id, run = await self.stale_cache()
        bystander = self.bystander_file(room_id).parents[1].name
        await self.service.recover_native(room_id, str(uuid4()),
                                          run_id=run["id"], revision=run["revision"], digest=run["digest"])
        self.assertGreater(len(self.audits), 1)
        self.assertEqual(self.reported_changes(room_id), [[{"provider": bystander, "paths": ["main.py"]}]])
        await self.settle()

    async def test_recover_native_is_not_refused_by_a_stale_cached_refusal(self):
        # Catches: recover-native gating on the cached poll verdict, so a
        # refusal that no longer holds keeps refusing until the cache expires.
        room_id = await self.stopped_room()
        self.service._recovery_display_key = lambda *args: "frozen"
        counted, refuse = self.service._audit_native_recovery, [True]
        def audit(*args, **kwargs):
            if refuse[0]:
                self.audits.append(kwargs)
                raise RoomError("native_recovery_workspace_unavailable")
            return counted(*args, **kwargs)
        self.service._audit_native_recovery = audit
        self.assertIs((await self.service.read_room(room_id))["current_run"]["can_recover_native"], False)
        refuse[0] = False
        run = (await self.service.read_room(room_id))["current_run"]
        self.assertIs(run["can_recover_native"], False, "the frozen key makes the poll reuse the old verdict")
        self.assertEqual(len(self.audits), 1)
        calls = len(self.fake.calls)
        await self.service.recover_native(room_id, str(uuid4()),
                                          run_id=run["id"], revision=run["revision"], digest=run["digest"])
        await self.settle()
        self.assertGreater(len(self.fake.calls), calls, "the fresh audit allowed the recovery")
        self.assertNotEqual(self.service.store.snapshot(room_id)["current_run"]["id"], run["id"])

    async def test_automatic_continue_audits_afresh_despite_a_stale_cache(self):
        # Catches: the host pressing 继续 for the user on the cached poll
        # verdict instead of a fresh audit of the private trees.
        room_id, run = await self.stale_cache()
        bystander = self.bystander_file(room_id).parents[1].name
        stop_reason = self.service.store.snapshot(room_id)["team"]["stop_reason"]
        await self.service._auto_continue(room_id, run["id"], stop_reason)
        self.assertGreater(len(self.audits), 1)
        self.assertEqual(self.reported_changes(room_id), [[{"provider": bystander, "paths": ["main.py"]}]])
        await self.settle()


class ListSnapshotTests(unittest.TestCase):
    def test_snapshot_without_events_keeps_job_inspection_flags(self):
        # Catches: the room list's timeline-free snapshot dropping a job's
        # partner_handoff_inspection flag, or silently returning an empty
        # timeline that a reader could mistake for a room without events.
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            store = RoomStore(Path(directory) / "rooms.sqlite3")
            room_id, _ = store.create_room("A fictional request", "claude", str(uuid4()))
            job = store.claim(room_id, "claude")
            with store._connection(write=True) as db:
                store._event(db, room_id, "partner_handoff_inspection", sender="system", job_id=job["id"])
            full, light = store.snapshot(room_id), store.snapshot(room_id, events=False)
            self.assertNotIn("events", light)
            self.assertEqual(light["jobs"], full["jobs"])
            self.assertTrue(any(item["partner_handoff_inspection"] for item in light["jobs"]))
            self.assertEqual({key: value for key, value in full.items() if key != "events"}, light)


if __name__ == "__main__":
    unittest.main()
