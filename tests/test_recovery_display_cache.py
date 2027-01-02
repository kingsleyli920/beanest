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
from wait_support import poll_async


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
        # A starting call computes the room's state on a thread (_keep_state_warm).
        # One still running would add its audit and projection to what a test
        # counts; one that ended after the stop leaves an audit and a state that
        # a test's first read would reuse. Each test counts from a room nobody
        # has read since it stopped.
        await poll_async(lambda: not self.service._display_flights, timeout=10,
                         describe=lambda: f"display computations still running: {list(self.service._display_flights)}")
        self.service.display_changed(room_id)
        self.service._recovery_displays.pop(room_id, None)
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

    async def test_the_audit_reads_every_private_tree_at_once(self):
        # Catches the real 九烛 room on 2026-12-01: nine private trees of a large Godot project were read one after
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
        # Catches: an unmoved room audited again at every 30-second expiry,
        # which with a 90,000-file tree kept the service near a fifth of a
        # core while its window was open (real room, 2026-12-11). Since then
        # an unchanged key keeps the outcome up to the five-minute maximum.
        now[0] += 2
        await self.service.read_room(room_id)
        self.assertEqual(len(self.audits), 1)
        now[0] += 268
        await self.service.read_room(room_id)
        self.assertEqual(len(self.audits), 1)
        now[0] += 2
        await self.service.read_room(room_id)
        self.assertEqual(len(self.audits), 2)

    async def test_an_edit_seen_at_the_expiry_audits_again(self):
        # Catches: the unmoved-room shortcut keeping an outcome although a
        # private file changed since the audit behind it.
        room_id = await self.stopped_room()
        now = [self.service.clock()]
        self.service.clock = lambda: now[0]
        await self.service.read_room(room_id)
        self.bystander_file(room_id, "lib/extra.py").write_text("EXTRA = 2222\n")
        now[0] += 31
        await self.service.read_room(room_id)
        self.assertEqual(len(self.audits), 2)

    async def test_an_audit_that_took_seconds_is_kept_ten_times_as_long(self):
        # Catches: a six-second audit of a large project's trees repeated every
        # 30 seconds on the shared loop, a freeze the user feels as a stuck click.
        room_id = await self.stopped_room()
        now = [self.service.clock()]
        self.service.clock = lambda: now[0]
        ahead = [0.0]
        counter = time.perf_counter
        audit = self.service._audit_native_recovery
        def slow(*args, **kwargs):
            ahead[0] += 6.0   # the audit "took" six seconds
            return audit(*args, **kwargs)
        self.service._audit_native_recovery = slow
        with patch("local_agent_coordinator.room_service.time.perf_counter", lambda: counter() + ahead[0]):
            await self.service.read_room(room_id)
            now[0] += 59
            await self.service.read_room(room_id)
            self.assertEqual(len(self.audits), 1)
            now[0] += 2
            await self.service.read_room(room_id)
            await self.refreshed()
            # Unmoved at its expiry: the trees are stat()ed, not audited again.
            self.assertEqual(len(self.audits), 1)
            now[0] += 240
            await self.service.read_room(room_id)
            await self.refreshed()
            self.assertEqual(len(self.audits), 2)

    async def refreshed(self):
        for _ in range(200):
            if not self.service._recovery_refreshing:
                return
            await asyncio.sleep(0.05)
        self.fail("the background audit never finished")

    async def test_a_slow_audit_is_refreshed_off_the_thread_that_answers(self):
        # Catches: every expiry of a large room's audit running its six
        # seconds on the shared loop, so each window request waited behind it.
        # The read answers with the last outcome; the audit runs elsewhere,
        # and its result is what the following read shows.
        room_id = await self.stopped_room()
        now = [self.service.clock()]
        self.service.clock = lambda: now[0]
        ahead, threads = [0.0], []
        counter = time.perf_counter
        audit = self.service._audit_native_recovery
        answers = [None]   # first the real audit, then a refusal
        def slow(*args, **kwargs):
            ahead[0] += 6.0
            threads.append(threading.current_thread())
            if answers[0]:
                raise RoomError(answers[0])
            return audit(*args, **kwargs)
        self.service._audit_native_recovery = slow
        with patch("local_agent_coordinator.room_service.time.perf_counter", lambda: counter() + ahead[0]):
            first = (await self.service.read_room(room_id))["current_run"]
            self.assertIs(first["can_recover_native"], True)
            self.assertEqual(threads, [threading.current_thread()])
            answers[0] = "native_recovery_unpublished_changes"
            now[0] += 301   # Past the maximum an unmoved room's outcome is kept.
            stale = (await self.service.read_room(room_id))["current_run"]
            self.assertIs(stale["can_recover_native"], True, "the read answered before the new audit")
            await self.refreshed()
            self.assertEqual(len(threads), 2)
            self.assertIsNot(threads[1], threading.current_thread())
            shown = (await self.service.read_room(room_id))["current_run"]
            self.assertIs(shown["can_recover_native"], False)
            self.assertEqual(shown["native_recovery_reason"], "native_recovery_unpublished_changes")
            self.assertEqual(len(threads), 2)

    async def test_one_action_audits_once_before_it_acts(self):
        # Catches: one 继续 reading the room three times on its way to acting
        # and auditing every private tree each time (three nine-second audits
        # on the shared loop before the message was even recorded).
        room_id = await self.stopped_room()
        now = [self.service.clock()]
        self.service.clock = lambda: now[0]
        audit = self.service._audit_native_recovery
        def long(*args, **kwargs):
            now[0] += 90   # the audit itself outlasts the reuse window
            return audit(*args, **kwargs)
        self.service._audit_native_recovery = long
        for _ in range(3):
            run = self.service._snapshot(room_id)["current_run"]
            self.assertIs(run["can_recover_native"], True)
            now[0] += 5
        self.assertEqual(len(self.audits), 1)

    async def test_one_action_walks_the_private_trees_once(self):
        # Catches: every read inside one 继续 statting each file every
        # partner holds again (seconds each time in a 100,000-file project,
        # all on the loop the other rooms share), though nothing had changed.
        room_id = await self.stopped_room()
        key = self.service._recovery_display_key
        walks = []
        def counted(*args, trees=True, **kwargs):
            if trees:
                walks.append(1)
            return key(*args, trees=trees, **kwargs)
        self.service._recovery_display_key = counted
        with self.service._one_action(room_id):
            for _ in range(4):
                self.assertIs(self.service._snapshot(room_id)["current_run"]["can_recover_native"], True)
        self.assertEqual((len(walks), len(self.audits)), (1, 1))
        # The next action walks again: an edit made between two actions is seen at once.
        target = self.bystander_file(room_id, "lib/extra.py")
        target.write_text("EXTRA = 22\n")
        with self.service._one_action(room_id):
            self.service._snapshot(room_id)
            self.service._snapshot(room_id)
        self.assertEqual(len(self.audits), 2)
        self.assertEqual((self.service._actions, self.service._action_audits), (set(), {}))

    async def test_retiring_a_partner_reads_the_project_not_the_whole_room(self):
        # Catches: each retired partner costing a full read of the room on
        # every wake (0.7 s each in the 130,000-event room), and the lighter
        # read drifting from the files and revision the room itself reports.
        room_id = await self.stopped_room()
        self.bystander_file(room_id, "lib/extra.py").write_text("EXTRA = 22\n")
        full = self.service._snapshot(room_id)["project"]
        light = self.service._dispatch_project(room_id)
        self.assertTrue(full["files"])
        self.assertEqual((light["revision"], light["files"]), (full["revision"], full["files"]))
        with self.service._one_action(room_id):
            inside = self.service._dispatch_project(room_id)
        self.assertEqual((inside["revision"], inside["files"]), (full["revision"], full["files"]))
        reads = []
        original = self.service._snapshot
        self.service._snapshot = lambda *args, **kwargs: reads.append(args) or original(*args, **kwargs)
        self.service._retire_quota(room_id, "codex", "agent_quota_exhausted")
        self.assertEqual(reads, [])

    async def test_an_action_after_an_in_place_edit_audits_again(self):
        # Catches: the reuse between an action's reads hiding an edit made
        # in between; the stat signature of every tree is part of the key.
        room_id = await self.stopped_room()
        self.service._snapshot(room_id)
        target = self.bystander_file(room_id, "lib/extra.py")
        target.write_text("EXTRA = 22\n")
        self.service._snapshot(room_id)
        self.assertEqual(len(self.audits), 2)

    async def test_an_action_long_after_the_last_audit_audits_again(self):
        # Catches: an action trusting an audit from minutes ago; only reads
        # moments apart (one action) share one.
        room_id = await self.stopped_room()
        now = [self.service.clock()]
        self.service.clock = lambda: now[0]
        self.service._snapshot(room_id)
        now[0] += 61
        self.service._snapshot(room_id)
        self.assertEqual(len(self.audits), 2)

    async def stale_cache(self):
        """A poll cached "recoverable"; then the tree changed in a way the key
        misses (simulated by freezing the key), so polls still say recoverable."""
        room_id = await self.stopped_room()
        self.service._recovery_display_key = lambda *args, **options: "frozen"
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
        self.service._recovery_display_key = lambda *args, **options: "frozen"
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


class SlowDisplayReadTests(unittest.IsolatedAsyncioTestCase):
    """A long room's state takes seconds to project; the window polls every three."""
    asyncTearDown = native.NativeRoomServiceTests.asyncTearDown
    settle = native.NativeRoomServiceTests.settle
    handler = native.NativeRoomServiceTests.handler
    create = native.NativeRoomServiceTests.create
    fail_once = unconfirmed.UnconfirmedRestartTests.fail_once
    record_work = unconfirmed.UnconfirmedRestartTests.record_work
    stopped_room = RecoveryDisplayCacheTests.stopped_room

    async def asyncSetUp(self):
        await native.NativeRoomServiceTests.asyncSetUp(self)

    def count_projections(self):
        self.projections = 0
        snapshot = self.service._snapshot
        def counted(*args, **kwargs):
            self.projections += 1
            return snapshot(*args, **kwargs)
        self.service._snapshot = counted

    def record(self, room_id, kind, **fields):
        with self.service.store._connection(write=True) as db:
            self.service.store._event(db, room_id, kind, sender="system", **fields)

    async def test_a_short_room_is_read_afresh_on_every_poll(self):
        # Catches: reuse applied to every room, which would show a small room's
        # state up to half a minute late for no gain.
        room_id = await self.stopped_room()
        self.count_projections()
        await self.service.read_room_state(room_id)
        await self.service.read_room_state(room_id)
        self.assertEqual(self.projections, 2)

    async def test_a_slow_state_read_is_reused_while_the_room_stands_still(self):
        # Catches: every poll projecting a long room again on the shared loop,
        # which kept the desktop service at 97% CPU and left a sent message
        # waiting behind the polls.
        room_id = await self.stopped_room()
        self.count_projections()
        with patch("local_agent_coordinator.room_service._DISPLAY_REUSE_MIN_COST", 0):
            first = await self.service.read_room_state(room_id)
            second = await self.service.read_room_state(room_id)
            self.assertEqual(self.projections, 1)
            self.assertEqual(second, first)
            # A call's progress stream does not make the state stale, but the
            # window must still be pointed at the new event to show it.
            self.record(room_id, "native_tool_activity", job_id=str(uuid4()), tool="fictional")
            third = await self.service.read_room_state(room_id)
            self.assertEqual(self.projections, 1)
            self.assertEqual(third["through_seq"], first["through_seq"] + 1)
            # Anything else recorded in the room is read at once.
            self.record(room_id, "warning", code="fictional_test_warning")
            fourth = await self.service.read_room_state(room_id)
            self.assertEqual(self.projections, 2)
            self.assertEqual(fourth["through_seq"], first["through_seq"] + 2)
            # So is the state after any request acted on something.
            await self.service.read_room_state(room_id)
            self.assertEqual(self.projections, 2)
            self.service.display_changed()
            await self.service.read_room_state(room_id)
            self.assertEqual(self.projections, 3)

    async def test_a_reused_state_read_expires(self):
        # Catches: a reused answer that never expires, hiding what no event
        # records (a partner's quota coming back, a file edited in a tree).
        # The expired read answers with what it had; the state is computed
        # again on a thread, and that is what the next read shows.
        room_id = await self.stopped_room()
        self.count_projections()
        with patch("local_agent_coordinator.room_service._DISPLAY_REUSE_MIN_COST", 0):
            first = await self.service.read_room_state(room_id)
            key = ("state", room_id)
            version, expires, value = self.service._display_reads[key]
            self.assertGreaterEqual(expires - time.monotonic(), 9)
            self.assertLessEqual(expires - time.monotonic(), 30)
            self.service._display_reads[key] = (version, time.monotonic() - 1, value)
            self.assertEqual(await self.service.read_room_state(room_id), first)
            for _ in range(200):
                if not self.service._display_flights:
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(self.projections, 2)
            self.assertIsNot(self.service._display_reads[key][2], value)
            self.assertGreaterEqual(self.service._display_reads[key][1] - time.monotonic(), 9)

    async def test_the_room_list_reuses_a_slow_room_too(self):
        # Catches: the list, polled with the state, projecting every long room again.
        room_id = await self.stopped_room()
        self.count_projections()
        with patch("local_agent_coordinator.room_service._DISPLAY_REUSE_MIN_COST", 0):
            first = await self.service.list_rooms()
            listed = self.projections
            self.assertGreaterEqual(listed, 1)
            second = await self.service.list_rooms()
            self.assertEqual(self.projections, listed)
            self.assertEqual(second, first)
            self.record(room_id, "warning", code="fictional_test_warning")
            await self.service.list_rooms()
            self.assertEqual(self.projections, listed + 1)

    async def test_the_room_list_reuses_its_rows_from_a_much_lower_cost_than_a_room_read(self):
        # Catches: the list projecting every working room on every 3 s poll for
        # six fields (more than half of a working service's loop, 2026-12-11);
        # and the lower bar leaking to the room's own state, which a short room
        # must still read afresh.
        from local_agent_coordinator import room_service
        self.assertEqual((room_service._LISTED_REUSE_MIN_COST, room_service._DISPLAY_REUSE_MIN_COST), (0.02, 0.15))
        room_id = await self.stopped_room()
        self.count_projections()
        with patch("local_agent_coordinator.room_service._LISTED_REUSE_MIN_COST", 0):
            first = await self.service.list_rooms()
            listed = self.projections
            self.assertGreaterEqual(listed, 1)
            self.assertEqual(await self.service.list_rooms(), first)
            self.assertEqual(self.projections, listed)
            await self.service.read_room_state(room_id)
            await self.service.read_room_state(room_id)
            self.assertEqual(self.projections, listed + 2)
            # Anything recorded in the room is listed at once.
            self.record(room_id, "warning", code="fictional_test_warning")
            await self.service.list_rooms()
            self.assertEqual(self.projections, 2 * listed + 2)
        # A row that was quick to compute is computed again.
        self.service.display_changed()
        with patch("local_agent_coordinator.room_service._LISTED_REUSE_MIN_COST", 60):
            before = self.projections
            await self.service.list_rooms()
            await self.service.list_rooms()
            self.assertEqual(self.projections, before + 2 * listed)

    async def test_a_slow_tree_walk_is_not_repeated_on_every_poll(self):
        # Catches: the reuse key itself statting every file each partner holds
        # (88,000 on the room this came from, a second per poll) to decide
        # that nothing changed.
        room_id = await self.stopped_room()
        await self.service.read_room(room_id)
        walks = []
        signature = native_workspace.tree_signature
        def counted(paths):
            walks.append(1)
            return signature(paths)
        with patch.object(native_workspace, "tree_signature", counted):
            await self.service.read_room(room_id)
            self.assertGreaterEqual(len(walks), 1, "a quick walk is repeated, so an edit shows at once")
            walks.clear()
            with patch("local_agent_coordinator.room_service._DISPLAY_REUSE_MIN_COST", 0):
                await self.service.read_room(room_id)   # records the walk as slow
                walks.clear()
                await self.service.read_room(room_id)
                self.assertEqual(walks, [])
                # The room's own records still count on every poll.
                self.record(room_id, "warning", code="fictional_test_warning")
                await self.service.read_room(room_id)
                self.assertGreaterEqual(len(walks), 1)
        self.assertEqual(len(self.audits), 2)

    async def test_starting_gives_the_query_planner_statistics(self):
        # Catches: a store with no statistics, where every by-kind event query
        # walked the room's whole timeline (0.3 s each on a 156,000-event room).
        import sqlite3
        def analysed():
            db = sqlite3.connect(self.service.store.path)
            try:
                return {row[0] for row in db.execute("SELECT tbl FROM sqlite_stat1")}
            finally:
                db.close()
        analysed()  # Starting the service ran it: the statistics table exists.
        await self.stopped_room()
        self.assertNotIn("events", analysed())
        self.service.store.refresh_statistics()
        self.assertIn("events", analysed())
