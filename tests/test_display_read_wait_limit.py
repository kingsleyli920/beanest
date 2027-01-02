"""A read of a room that only moved under a value it kept (something was recorded
there, no request acted) waits a bounded time for the fresh computation and then
answers with that value; a read after a request acted still waits for what it did.

Synthetic rooms on a real SQLite store; no provider calls."""
import asyncio
import time
import unittest
from unittest.mock import patch

from local_agent_coordinator import room_service
from test_display_read_refresh import DisplayFixture
from wait_support import within


class DisplayReadWaitLimitTests(DisplayFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        # Every state computation is kept, however quickly it ran; the limit is short for the test.
        for patcher in (patch.object(room_service, "_DISPLAY_REUSE_MIN_COST", 0),
                        patch.object(room_service, "_DISPLAY_FRESH_WAIT_SECONDS", 0.3)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def shows(self, state):
        return state["collaboration"]["outcome"]["state"]

    async def test_a_slow_fresh_read_answers_with_the_kept_value_and_the_next_shows_what_it_found(self):
        # Catches: a room whose partners record something every few seconds, on a machine
        # where each state computation took 12-77 s, leaving every read waiting past the
        # window's 20 s timeout, so the window showed only "this read timed out" (2026-12-29).
        room = await self.room()
        self.outcome[0] = "before"
        self.assertEqual(self.shows(await self.service.read_room_state(room)), "before")
        gate = self.hold(room)
        self.outcome[0] = "after"
        self.record(room, "warning", sender="system", code="fictional_test_warning")
        started = time.monotonic()
        self.assertEqual(self.shows(await within(self.service.read_room_state(room), 3)), "before")
        self.assertLess(time.monotonic() - started, 2, "the read waited past its limit")
        await self.reached(room)
        # The room moves again while that computation runs: the next read shows the kept
        # value at once instead of waiting for the running one to end and computing again.
        self.record(room, "warning", sender="system", code="fictional_test_warning")
        started = time.monotonic()
        self.assertEqual(self.shows(await within(self.service.read_room_state(room), 3)), "before")
        self.assertLess(time.monotonic() - started, 0.25, "the read waited while an older computation ran")
        gate.set()
        await self.refreshed()
        self.assertEqual(self.shows(await within(self.service.read_room_state(room), 3)), "after")

    async def test_a_read_after_a_request_acted_waits_for_what_it_did(self):
        # Catches: the limit answering with a value from before the user's own action,
        # so what the user just did would not show when the read returns.
        room = await self.room()
        self.outcome[0] = "before"
        self.assertEqual(self.shows(await self.service.read_room_state(room)), "before")
        gate = self.hold(room)
        self.outcome[0] = "after"
        self.service.display_changed(room)
        reading = asyncio.create_task(self.service.read_room_state(room))
        await self.reached(room)
        await asyncio.sleep(0.6)   # twice the limit
        self.assertFalse(reading.done(), "a read after a request acted answered without what it did")
        gate.set()
        self.assertEqual(self.shows(await within(reading, 5)), "after")

    async def test_the_first_read_after_a_start_shares_the_state_a_starting_call_is_computing(self):
        # Catches the window's first read after a restart: nothing kept to show, so it waited for a
        # whole computation (19-32 s on a loaded machine, 2027-01-01) and showed "this read timed out";
        # with one already running for a starting call, it waited for that and then computed its own.
        room = await self.room()
        self.service.display_changed(room)   # as after a start: nothing of the room is kept
        gate = self.hold(room)
        self.outcome[0] = "warm"
        before = len(self.computed)
        self.service._keep_state_warm(room)
        await self.reached(room)
        self.service._keep_state_warm(room)   # a second call starting: still one computation
        self.record(room, "warning", sender="system", code="fictional_test_warning")   # the room moves meanwhile
        reading = asyncio.create_task(self.service.read_room_state(room))
        await asyncio.sleep(0.1)
        gate.set()
        self.assertEqual(self.shows(await within(reading, 5)), "warm")
        self.assertEqual(len(self.computed) - before, 1, "the read computed the state once more")
        # Kept now: a call that starts next computes nothing.
        self.service._keep_state_warm(room)
        self.assertNotIn(("state", room), self.service._display_flights)

    async def test_a_read_after_a_request_acted_does_not_share_a_computation_from_before_it(self):
        # Catches the sharing above answering with a state from before the user's own action.
        room = await self.room()
        self.service.display_changed(room)
        gate = self.hold(room)
        self.outcome[0] = "before"
        self.service._keep_state_warm(room)
        await self.reached(room)
        self.service.display_changed(room)   # a request acted while it ran
        self.outcome[0] = "after"
        reading = asyncio.create_task(self.service.read_room_state(room))
        await asyncio.sleep(0.1)
        gate.set()
        self.assertEqual(self.shows(await within(reading, 5)), "after")


if __name__ == "__main__":
    unittest.main()
