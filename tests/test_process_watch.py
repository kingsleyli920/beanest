"""A call's tracker reads the process table without starting ps each time."""
import asyncio
import os
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from local_agent_coordinator import native_adapters as native

PRINTED = {7: (1, 7, "Mon Jan 5 03:04:05 2026", "Ss")}
DIRECT = {7: (1, 7, "Mon Jan 5 03:04:05 2026", "S"), 8: (7, 7, "Mon Jan 5 03:04:06 2026", "S")}


class ProcessWatchTests(unittest.IsolatedAsyncioTestCase):
    def test_a_start_time_is_written_as_the_one_kept_from_ps(self):
        # Catches: a day below ten written "05" where ps, once split and joined,
        # gives "5": every identity recorded by the tracker would then be a
        # stranger to cleanup, which would end nothing and call it clean.
        self.assertEqual(native._started_text(time.mktime((2026, 1, 5, 3, 4, 5, 0, 0, -1))), "Mon Jan 5 03:04:05 2026")
        self.assertEqual(native._started_text(time.mktime((2026, 12, 31, 23, 59, 0, 0, 0, -1))), "Thu Dec 31 23:59:00 2026")

    async def test_the_direct_table_gives_a_new_child_the_identity_ps_gives_it(self):
        # Catches: reading the wrong field of the system's record (parent,
        # group or start time), or a start time a second or a zone off ps.
        if native._processes_without_ps() is None:
            self.skipTest("this system has no direct process table")
        child = await asyncio.create_subprocess_exec(sys.executable, "-c", "import time; time.sleep(30)",
                                                     start_new_session=True)
        try:
            await asyncio.sleep(0.3)
            direct, printed = native._processes_without_ps(), native._processes()
            self.assertEqual(direct[child.pid][:2], (os.getpid(), child.pid))
            self.assertEqual(direct[child.pid][:3], printed[child.pid][:3])
            self.assertEqual(direct[os.getpid()][:3], printed[os.getpid()][:3])
            # Every user's processes, as ps -a gives them: launchd is root's.
            self.assertEqual(direct[1][:3], printed[1][:3])
            self.assertNotIn(0, direct)
            # A child that exited and was not collected is still there, marked as ps marks it.
            gone = subprocess.Popen([sys.executable, "-c", "pass"])
            try:
                await asyncio.sleep(0.5)
                self.assertEqual(native._processes_without_ps()[gone.pid][3], "Z")
                self.assertIn("Z", native._processes()[gone.pid][3])
            finally:
                gone.wait()
            owned = {}
            native._remember(child.pid, owned, direct)
            self.assertEqual(owned, {child.pid: printed[child.pid][2]})
        finally:
            child.kill()
            await child.wait()

    def _counted(self, direct=DIRECT, trusted=True):
        calls = []

        def printed():
            calls.append("ps")
            return PRINTED

        def without():
            calls.append("direct")
            return direct

        return calls, (patch.object(native, "_processes", side_effect=printed),
                       patch.object(native, "_processes_without_ps", side_effect=without),
                       patch.object(native, "_WATCH_TRUSTED", trusted))

    def test_a_watch_starts_with_ps_then_reads_directly_and_returns_to_ps_every_two_seconds(self):
        # Catches: ps started at every look (a quarter of a core for each call
        # at work), and ps never run again, which would leave another user's
        # process under the call unseen for the whole call.
        calls, patches = self._counted()
        now = [100.0]
        with patches[0], patches[1], patches[2], patch.object(native.time, "monotonic", side_effect=lambda: now[0]):
            watch = native._ProcessWatch()
            self.assertIs(watch.table(), PRINTED)
            now[0] = 100.1
            self.assertIs(watch.table(), DIRECT)
            now[0] = 101.9
            self.assertIs(watch.table(), DIRECT)
            now[0] = 102.0
            self.assertIs(watch.table(), PRINTED)
            now[0] = 102.1
            self.assertIs(watch.table(), DIRECT)
            self.assertIs(native._ProcessWatch().table(), PRINTED)  # Each call's own first look is ps.
        self.assertEqual(calls, ["ps", "direct", "direct", "ps", "direct", "ps"])

    def test_a_watch_keeps_to_ps_where_the_direct_table_is_missing_or_not_trusted(self):
        # Catches: a system without the direct table (Linux), or one where it
        # was seen to disagree with ps, tracking from it anyway.
        for direct, trusted, expected in ((None, True, ["ps", "direct", "ps"]), (DIRECT, False, ["ps", "ps"])):
            calls, patches = self._counted(direct, trusted)
            with patches[0], patches[1], patches[2]:
                watch = native._ProcessWatch()
                self.assertIs(watch.table(), PRINTED)
                self.assertIs(watch.table(), PRINTED)
            self.assertEqual(calls, expected)

    def test_the_direct_table_is_trusted_only_after_agreeing_with_ps(self):
        # Catches: trusting a table whose identities differ from ps (cleanup
        # would not recognize what the tracker recorded), and distrusting it
        # because a process ended between the two reads.
        me = os.getpid()
        printed = {me: (1, me, "Mon Jan 5 03:04:05 2026", "Ss"), 7: (me, 7, "Mon Jan 5 03:04:06 2026", "S")}
        agreeing = {me: (1, me, "Mon Jan 5 03:04:05 2026", "S"), 9: (me, 9, "Mon Jan 5 03:04:07 2026", "S")}
        cases = ((agreeing, True),
                 ({**agreeing, 7: (me, 7, "Mon Jan 05 03:04:06 2026", "S")}, False),   # another start time
                 ({**agreeing, 7: (1, 7, "Mon Jan 5 03:04:06 2026", "S")}, False),     # another parent
                 ({**agreeing, 7: (me, me, "Mon Jan 5 03:04:06 2026", "S")}, False),   # another group
                 ({9: (me, 9, "Mon Jan 5 03:04:07 2026", "S")}, False),                # this process not in it
                 (None, False))
        for direct, expected in cases:
            with patch.object(native, "_processes", return_value=printed), \
                    patch.object(native, "_processes_without_ps", return_value=direct), \
                    patch.object(native, "_WATCH_TRUSTED", None):
                self.assertIs(native._without_ps_agrees(), expected)
                self.assertIs(native._WATCH_TRUSTED, expected)

    def test_the_comparison_with_ps_is_made_once(self):
        # Catches: comparing at every look, which would start ps as often as before.
        me = os.getpid()
        table = {me: (1, me, "Mon Jan 5 03:04:05 2026", "S")}
        with patch.object(native, "_processes", return_value=table) as printed, \
                patch.object(native, "_processes_without_ps", return_value=table), \
                patch.object(native, "_WATCH_TRUSTED", None):
            self.assertIs(native._without_ps_agrees(), True)
            self.assertIs(native._without_ps_agrees(), True)
            self.assertEqual(printed.call_count, 1)


if __name__ == "__main__":
    unittest.main()
