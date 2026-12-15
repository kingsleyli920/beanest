"""Synthetic rooms on a real SQLite store; no provider calls."""
import asyncio
import json
import os
from pathlib import Path
import stat
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from local_agent_coordinator import room_service
from local_agent_coordinator.room_service import RoomService
from test_room_service import FakeInvoke
from wait_support import within


GOAL = "A fictional goal whose words must never reach the log"


class SlowReadLogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.service = RoomService(self.root / "rooms.sqlite3", self.root / "workspaces", invoke=FakeInvoke())
        self.log = self.root / "slow-reads.jsonl"

    async def asyncTearDown(self):
        await self.service.shutdown()
        self.directory.cleanup()

    async def room(self, **options):
        created = await self.service.create_room(GOAL, "claude", str(uuid4()), **options)
        async def idle():
            while any(not task.done() for task in self.service._workers.values()):
                await asyncio.sleep(0.005)
        await within(idle(), 2)
        return created["room"]["id"]

    def slow_collaboration(self, seconds):
        """The collaboration view of every read takes this much longer."""
        original = room_service.collaboration_view
        def slow(*args, **kwargs):
            time.sleep(seconds)
            return original(*args, **kwargs)
        return patch.object(room_service, "collaboration_view", slow)

    def lines(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    async def test_a_slow_display_read_writes_one_line_of_times_and_counts(self):
        # Catches: a slow read leaving no trace of where its time went, a line
        # missing a field the report is read by, time charged to the wrong phase,
        # time a computation spent on its own thread charged to the thread that
        # answers every request (or the other way round), or any of the room's
        # own words written to the log.
        room_id = await self.room(participants=["claude", "codex"], collaboration=True)
        self.assertFalse(self.log.exists())
        with self.slow_collaboration(0.6):
            state = await self.service.read_room_state(room_id)
            await self.service.read_room(room_id)
        self.assertEqual(state["room"]["id"], room_id)
        first, second = self.lines()
        self.assertEqual(set(first), {"at", "read", "room_id", "reused", "total_ms", "loop_ms", "phases_ms", "counts", "display"})
        self.assertEqual(set(second), {"at", "read", "room_id", "reused", "total_ms", "loop_ms", "phases_ms", "counts"})
        self.assertEqual((first["read"], first["room_id"], first["reused"]), ("state", room_id, False))
        self.assertEqual(set(first["display"]), {"read", "why", "thread_ms"})
        self.assertEqual((first["display"]["read"], first["display"]["why"]), ("computed", "uncached"))
        self.assertGreaterEqual(first["display"]["thread_ms"], 600)
        # The state was computed on a thread: the reader waited for it, the loop did not.
        self.assertLess(first["loop_ms"], 300)
        self.assertEqual((second["read"], second["room_id"], second["reused"]), ("room", room_id, False))
        # The full room read is still computed on the loop, all of it.
        self.assertEqual(second["loop_ms"], second["total_ms"])
        self.assertLessEqual(abs(first["at"] - time.time()), 60)
        self.assertGreaterEqual(first["total_ms"], 600)
        self.assertGreaterEqual(first["phases_ms"]["collaboration"], 600)
        self.assertLess(first["phases_ms"]["store"], 600)
        self.assertTrue({"store", "collaboration", "run", "recovery", "continuation", "activity", "projection"}
                        <= set(first["phases_ms"]))
        self.assertNotIn("projection", second["phases_ms"])
        self.assertLessEqual(sum(first["phases_ms"].values()), first["total_ms"] + 1)
        self.assertEqual(set(first["counts"]), {"events", "jobs", "tasks", "files"})
        self.assertTrue(all(isinstance(value, int) and value >= 0 for value in first["counts"].values()))
        self.assertGreater(first["counts"]["events"], 0)
        self.assertNotIn("fictional goal", self.log.read_text())
        self.assertEqual(stat.S_IMODE(os.stat(self.log).st_mode), 0o600)

    async def test_a_fast_read_writes_nothing(self):
        # Catches: every poll appending a line (the file would fill in minutes
        # and the slow ones would drown), or the threshold drifting from 0.5 s.
        self.assertEqual(room_service._SLOW_READ_SECONDS, 0.5)
        room_id = await self.room()
        for _ in range(3):
            await self.service.read_room_state(room_id)
            await self.service.read_room(room_id)
        self.assertFalse(self.log.exists())

    async def test_a_failed_write_leaves_the_read_untouched(self):
        # Catches: the diagnostic line turning a slow read into a failed one.
        room_id = await self.room()
        expected = await self.service.read_room_state(room_id)
        self.log.mkdir()  # Nothing can be appended to a directory.
        with self.slow_collaboration(0.55):
            state = await self.service.read_room_state(room_id)
            snapshot = await self.service.read_room(room_id)
        self.assertEqual(state, expected)
        self.assertEqual(snapshot["room"]["id"], room_id)
        self.assertEqual(list(self.log.iterdir()), [])
        self.log.rmdir()
        self.service.display_changed()  # The slow read above was kept for reuse; read afresh.
        with self.slow_collaboration(0.55), patch.object(room_service, "_append_bounded", side_effect=RuntimeError("boom")) as append:
            self.assertEqual(await self.service.read_room_state(room_id), expected)
        self.assertEqual(append.call_count, 1)
        self.assertFalse(self.log.exists())

    async def test_a_log_past_one_megabyte_keeps_its_newer_half(self):
        # Catches: a log that grows without bound in a long-running service, or
        # a cut that leaves half a line at the top.
        self.assertEqual(room_service._SLOW_READ_LOG_BYTES, 1 << 20)
        filler = [json.dumps({"filler": index, "pad": "x" * 990}) for index in range(1060)]
        self.log.write_text("".join(line + "\n" for line in filler))
        before = self.log.stat().st_size
        self.assertGreater(before, 1 << 20)
        room_id = await self.room()
        with self.slow_collaboration(0.55):
            await self.service.read_room_state(room_id)
        lines = self.lines()
        self.assertLessEqual(self.log.stat().st_size, before // 2 + 2048)
        self.assertEqual(lines[-1]["room_id"], room_id)
        kept = [line["filler"] for line in lines[:-1]]
        self.assertEqual(kept, list(range(kept[0], 1060)))
        self.assertGreater(kept[0], 500)
        self.assertLess(kept[0], 560)
        self.assertFalse(self.log.with_name(self.log.name + ".tmp").exists())


if __name__ == "__main__":
    unittest.main()
