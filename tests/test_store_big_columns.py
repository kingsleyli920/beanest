"""A long room's state reads stay off its biggest stored values.

Each finished run keeps a snapshot of about 1 MB and each objective a project
baseline of about 700 KB. Kept in their own rows, every read of a later column
walked them: a real room of 200 runs read about 400 MB per state read and
timed out whenever the disk cache was cold (2027-01-01). Task lists sorted
through a temporary file on every read.
"""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from uuid import uuid4

from local_agent_coordinator.agent_registry import default_registry
from local_agent_coordinator.room_contract import RoomError
from local_agent_coordinator.room_service import RoomService
from local_agent_coordinator.room_store import RoomStore
from test_native_room_service import NativeTransport


POLICY = {"mode": "autonomous", "quota_failover": True}


class StoreBigColumnTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name).resolve() / "rooms.sqlite3"
        self.store = RoomStore(self.path)
        self.room = self.store.create_room("Fictional big-column fixture", "claude", str(uuid4()),
                                           collaboration=True, execution_policy=POLICY)[0]

    def tearDown(self):
        self.store.close()

    def reopen(self):
        self.store.close()
        self.store = RoomStore(self.path)

    def leave_old_layout(self, snapshot, baseline):
        """What the previous version left: both values in their own rows."""
        with self.store._connection(write=True) as db:
            run_id = db.execute("SELECT current_run_id FROM teams WHERE room_id=?", (self.room,)).fetchone()[0]
            objective_id = db.execute("SELECT objective_id FROM team_runs WHERE id=?", (run_id,)).fetchone()[0]
            self.assertIsNotNone(objective_id)
            db.execute("DELETE FROM team_run_snapshots")
            db.execute("DELETE FROM objective_baselines")
            db.execute("UPDATE team_runs SET snapshot_json=? WHERE id=?", (json.dumps(snapshot), run_id))
            db.execute("UPDATE objectives SET baseline_json=? WHERE id=?", (json.dumps(baseline), objective_id))
        return run_id

    def counts(self):
        with self.store._connection() as db:
            return [db.execute(sql).fetchone()[0] for sql in (
                "SELECT count(*) FROM team_runs WHERE snapshot_json IS NOT NULL",
                "SELECT count(*) FROM objectives WHERE baseline_json IS NOT NULL",
                "SELECT count(*) FROM team_run_snapshots", "SELECT count(*) FROM objective_baselines")]

    def test_values_an_older_version_left_in_their_rows_read_the_same_before_and_after_moving(self):
        # Catches: a read that only looks aside (older rooms lose their history until
        # moved), the move left out, or a move that loses or changes a value.
        snapshot = {"team": {"tasks": [{"id": "T1", "status": "accepted"}], "fixture": "s" * 200_000}}
        baseline = {"files": [{"path": "a.py", "digest": "d" * 64}], "fixture": "b" * 200_000}
        run_id = self.leave_old_layout(snapshot, baseline)
        self.reopen()
        self.assertEqual(self.counts(), [1, 1, 0, 0])  # opening the store moves nothing
        self.assertEqual(self.store.read_run(self.room, run_id)["team"], snapshot["team"])
        self.assertEqual(self.store.snapshot(self.room, events=False)["objective"]["baseline"], baseline)
        self.assertEqual(self.store.move_big_columns_aside(), 2)
        self.assertEqual(self.store.move_big_columns_aside(), 0)
        self.assertEqual(self.counts(), [0, 0, 1, 1])
        self.assertEqual(self.store.read_run(self.room, run_id)["team"], snapshot["team"])
        self.assertEqual(self.store.snapshot(self.room, events=False)["objective"]["baseline"], baseline)

    def test_a_move_takes_a_few_at_a_time(self):
        # Catches: a move that takes everything in one transaction again.
        with self.store._connection(write=True) as db:
            objective = self.store._team.objectives.current(db, self.room)
            for number in range(2, 6):
                db.execute("INSERT INTO team_runs(id,room_id,number,goal,created_at,deadline,call_limit,objective_id,snapshot_json) "
                           "VALUES (?,?,?,?,?,?,?,?,?)", (str(uuid4()), self.room, number, "g", 1.0, 0, 0, objective["id"], "{}"))
        self.assertEqual(self.store.move_big_columns_aside(batch=3), 3)
        self.assertEqual(self.store.move_big_columns_aside(batch=3), 1)
        self.assertEqual(self.store.move_big_columns_aside(batch=3), 0)

    def test_a_new_baseline_is_stored_aside_and_read_back(self):
        # Catches: a write path that still puts the baseline in the objective's row.
        with self.store._connection(write=True) as db:
            objective = self.store._team.objectives.current(db, self.room)
            self.store._team.objectives.save_baseline(db, objective["id"], {"files": ["a.py"]})
        with self.store._connection() as db:
            self.assertIsNone(db.execute("SELECT baseline_json FROM objectives WHERE id=?", (objective["id"],)).fetchone()[0])
        self.assertEqual(self.store.snapshot(self.room, events=False)["objective"]["baseline"], {"files": ["a.py"]})
        # A baseline written over one not yet moved replaces it, not the other way round.
        with self.store._connection(write=True) as db:
            db.execute("UPDATE objectives SET baseline_json=? WHERE id=?", (json.dumps({"files": ["old.py"]}), objective["id"]))
            self.store._team.objectives.save_baseline(db, objective["id"], {"files": ["b.py"]})
        self.assertEqual(self.store.snapshot(self.room, events=False)["objective"]["baseline"], {"files": ["b.py"]})
        with self.store._connection(write=True) as db:
            self.store._team.objectives.save_baseline(db, objective["id"], None)
        self.assertIsNone(self.store.snapshot(self.room, events=False)["objective"]["baseline"])

    def test_task_lists_come_in_write_order_without_a_sort_on_disk(self):
        # Catches: the index dropped (every read sorts) or sorts spilling to temporary files.
        with self.store._connection() as db:
            self.assertEqual(db.execute("PRAGMA temp_store").fetchone()[0], 2)
            plan = [row[3] for row in db.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM shared_tasks WHERE room_id=? AND run_id=? ORDER BY rowid", ("r", "x"))]
        self.assertFalse([step for step in plan if "TEMP B-TREE" in step], plan)

    def test_deleting_a_room_takes_its_snapshots_and_baselines_with_it(self):
        # Catches: side rows left behind, or their references blocking the deletion.
        with self.store._connection(write=True) as db:
            run_id = db.execute("SELECT current_run_id FROM teams WHERE room_id=?", (self.room,)).fetchone()[0]
            objective = self.store._team.objectives.current(db, self.room)
            db.execute("INSERT INTO team_run_snapshots VALUES (?,?,?)", (run_id, self.room, "{}"))
            db.execute("UPDATE jobs SET status='completed' WHERE room_id=?", (self.room,))  # the planning call ended
            self.store._team.objectives.save_baseline(db, objective["id"], {"files": []})
        self.store.preflight_room_purge(self.room)
        with self.store._connection(write=True) as db:
            self.store._purge_room_rows(db, self.room)
            self.assertEqual(db.execute("SELECT count(*) FROM team_run_snapshots").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM objective_baselines").fetchone()[0], 0)
            self.assertIsNone(db.execute("SELECT 1 FROM rooms WHERE id=?", (self.room,)).fetchone())
        with self.assertRaises(RoomError):
            self.store.snapshot(self.room)


class ServiceMovesBigColumnsTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_started_service_moves_what_an_older_version_left_in_the_rows(self):
        # Catches: nothing calling the move, so long rooms stay slow forever.
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        store = RoomStore(root / "rooms.sqlite3")
        room = store.create_room("Fictional big-column fixture", "claude", str(uuid4()),
                                 collaboration=True, execution_policy=POLICY)[0]
        with store._connection(write=True) as db:
            db.execute("UPDATE team_runs SET snapshot_json=? WHERE room_id=?", (json.dumps({"team": {}}), room))
            db.execute("UPDATE objectives SET baseline_json=? WHERE room_id=?", (json.dumps({"files": []}), room))
        store.close()
        service = RoomService(root / "rooms.sqlite3", root / "workspaces", native_invoke=NativeTransport(),
                              registry=default_registry())
        try:
            service._moving.join(10)
            self.assertFalse(service._moving.is_alive())
            with service.store._connection() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM team_runs WHERE snapshot_json IS NOT NULL").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM objectives WHERE baseline_json IS NOT NULL").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM team_run_snapshots").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT count(*) FROM objective_baselines").fetchone()[0], 1)
        finally:
            await service.shutdown()

    async def test_a_service_with_nothing_to_move_starts_no_thread(self):
        # Catches: a mover thread on every start, still writing beside a store being closed.
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        service = RoomService(root / "rooms.sqlite3", root / "workspaces", native_invoke=NativeTransport(),
                              registry=default_registry())
        try:
            self.assertIsNone(service._moving)
            self.assertFalse(service.store.big_columns_left())
        finally:
            await service.shutdown()


if __name__ == "__main__":
    unittest.main()
