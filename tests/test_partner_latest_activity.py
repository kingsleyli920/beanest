"""A partner's latest activity is found without walking everything it ever sent."""
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from local_agent_coordinator import room_store
from local_agent_coordinator.room_store import RoomStore

FULL = "seq=(SELECT max(seq) FROM events"


class PartnerLatestActivityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = [1000.0]
        self.store = RoomStore(Path(directory.name).resolve() / "rooms.sqlite3", clock=lambda: self.now[0])
        self.addCleanup(self.store.close)
        self.room, _ = self.store.create_room("Fictional room", "claude", str(uuid4()))

    def send(self, sender, at, room=None):
        self.now[0] = at
        with self.store._connection(write=True) as db:
            self.store._event(db, room or self.room, "warning", sender=sender, code="fixture")
            return db.execute("SELECT max(seq) FROM events").fetchone()[0]

    def latest(self, provider):
        """(latest_activity, whether the whole index was searched)."""
        statements = []
        connect = sqlite3.connect

        def traced(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with patch.object(room_store.sqlite3, "connect", side_effect=traced):
            value = self.store.monitor(provider)["latest_activity"]
        return value, any(FULL in statement for statement in statements)

    def test_only_later_events_are_searched_once_the_latest_is_known(self):
        # Catches: every poll walking the index over all a partner ever sent
        # (5 ms a partner on a real store, a fifth of a working loop's time);
        # and the shortcut missing a later event, or taking another sender's.
        self.send("codex", 1001.0)
        self.assertEqual(self.latest("codex"), (1001.0, True))
        self.assertEqual(self.latest("codex"), (1001.0, False))
        self.send("claude", 1002.0)
        self.send("system", 1003.0)
        self.assertEqual(self.latest("codex"), (1001.0, False))
        self.send("codex", 1004.0)
        self.send("codex", 1005.0)
        self.send("system", 1006.0)
        self.assertEqual(self.latest("codex"), (1005.0, False))
        self.assertEqual(self.latest("codex"), (1005.0, False))
        self.assertEqual(self.latest("claude")[0], 1002.0)

    def test_a_silent_partner_is_not_searched_for_from_its_last_event_each_time(self):
        # Catches: each poll reading every event since a partner last spoke
        # (2.4 ms a poll for one silent for a few thousand events), and the
        # fix missing what the partner sends after later events were deleted.
        self.send("codex", 1001.0)
        self.latest("codex")
        for index in range(5):
            self.send("system", 1002.0 + index)
        starts = []
        execute = room_store._LATER_FROM_SENDER

        def spy(provider):
            connect = sqlite3.connect

            def traced(*args, **kwargs):
                db = connect(*args, **kwargs)
                db.set_trace_callback(lambda statement: starts.append(statement) if "NOT INDEXED" in statement else None)
                return db

            with patch.object(room_store.sqlite3, "connect", side_effect=traced):
                return self.store.monitor(provider)["latest_activity"]

        top = self.send("system", 1010.0)
        self.assertEqual(spy("codex"), 1001.0)
        self.assertEqual(self.store._latest_sent["codex"][1], top)
        newest = self.send("codex", 1011.0)
        self.assertEqual(spy("codex"), 1011.0)
        self.assertEqual(self.store._latest_sent["codex"], (newest, newest))
        self.assertIn(f"seq>{top} ", starts[1])   # From where the last look ended, not from its last event.
        # Later events deleted: a position is never given out twice, so what comes next is still later.
        self.send("system", 1012.0)
        self.assertEqual(spy("codex"), 1011.0)
        with self.store._connection(write=True) as db:
            db.execute("DELETE FROM events WHERE seq>?", (newest,))
        again = self.send("codex", 1013.0)
        self.assertEqual(again, newest + 2)
        self.assertEqual(spy("codex"), 1013.0)
        self.assertEqual(len(starts), 4)
        self.assertEqual(execute, room_store._LATER_FROM_SENDER)

    def test_later_events_are_read_by_position_not_through_the_sender_index(self):
        # Catches: the planner answering "anything later from this partner?"
        # by walking every index entry of the partner (5 ms on a real store,
        # as slow as the search it replaced).
        with self.store._connection() as db:
            plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + room_store._LATER_FROM_SENDER, (5, "codex"))]
        self.assertEqual(plan, ["SEARCH events USING INTEGER PRIMARY KEY (rowid>?)"])

    def test_a_partner_with_nothing_sent_is_found_once_it_sends(self):
        # Catches: "nothing yet" being remembered as the answer.
        self.assertEqual(self.latest("kimi"), (None, True))
        self.send("kimi", 1010.0)
        self.assertEqual(self.latest("kimi")[0], 1010.0)

    def test_a_deleted_or_rewritten_event_starts_the_search_over(self):
        # Catches: the remembered event outliving its deletion (a removed
        # room), which would report activity that no longer exists or none at all.
        self.send("codex", 1001.0)
        newest = self.send("codex", 1002.0)
        self.assertEqual(self.latest("codex"), (1002.0, True))
        with self.store._connection(write=True) as db:
            db.execute("DELETE FROM events WHERE seq=?", (newest,))
        self.assertEqual(self.latest("codex"), (1001.0, True))
        self.assertEqual(self.latest("codex"), (1001.0, False))
        with self.store._connection(write=True) as db:
            db.execute("UPDATE events SET value_json=json_set(value_json,'$.sender','claude') "
                       "WHERE json_extract(value_json,'$.sender')='codex'")
        self.assertEqual(self.latest("codex"), (None, True))


if __name__ == "__main__":
    unittest.main()
