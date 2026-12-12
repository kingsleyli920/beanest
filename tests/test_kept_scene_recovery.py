"""A call whose outcome is unknown is not left for the user.

The host restarts on its own: the partner whose call ended first looks at the
scene read-only, in a new session, and says whether to carry on or redo; only
a question it puts to the user stops the room. The same scene is recovered a
bounded number of times, each after a longer pause, and then waits for the
user with the real reason shown.

Real SQLite boards, private trees and the real job loop; only the native
transport is synthetic.
"""
import unittest
from unittest.mock import patch

from local_agent_coordinator import room_service
import test_native_room_service as native
from test_native_room_service import native_reply


QUOTA_WITH_EDITS = {"status": "failed", "failure_code": "subscription_limit_reached", "native_execution": {
    "permission": "full_access", "tool_calls": 2, "tool_results": 2, "cleanup_confirmed": True,
    "side_effects_possible": True, "exit_code": 1, "duration_seconds": 0.01}}


class KeptSceneRecoveryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = native.NativeRoomServiceTests.asyncSetUp
    asyncTearDown = native.NativeRoomServiceTests.asyncTearDown
    settle = native.NativeRoomServiceTests.settle
    create = native.NativeRoomServiceTests.create
    base = native.NativeRoomServiceTests.handler

    def handler(self, agent, context, cwd):
        """Work fails like a quota stop mid-edit while self.failing; inspections answer self.inspection."""
        phase, task = context["job"]["job_phase"], context["task"]
        call = self.fake.calls[-1]
        self.seen.append((phase, agent, call["permission"], bool(context.get("native_partial_inspection")),
                          call["session_id"] is None))
        if context.get("native_partial_inspection"):
            self.fake.failure = None
            self.inspection_prompts.append(call["prompt"])
            self.assertEqual((cwd / "main.py").read_text(), "VALUE = 2\n", "the scene is shown as the ended call left it")
            return native_reply(context, [self.inspection(task)])
        if phase == "work" and self.failing:
            self.failing -= 1
            (cwd / "main.py").write_text("VALUE = 2\n")
            (cwd / "scratch.txt").write_text("A note the ended call left outside its task.\n")
            self.fake.failure = QUOTA_WITH_EDITS
            return native_reply(context)
        self.fake.failure = None
        if phase == "work":
            self.work_prompts.append(call["prompt"])
            (cwd / "main.py").write_text("VALUE = 2\n")
            return native_reply(context, [{"type": "complete", "task_id": task["id"], "result": "Kept the value already set."}],
                                unchanged=[{"path": "notes.md", "reason": "Notes still apply."}])
        if phase == "review":
            return native_reply(context, [{"type": "review", "task_id": task["id"], "verdict": "accept", "reason": "Read it."}])
        return self.base(agent, context, cwd)

    async def start(self, failing=1, inspection=None):
        self.seen, self.inspection_prompts, self.work_prompts = [], [], []
        self.failing = failing
        self.inspection = inspection or (lambda task: {"type": "complete", "task_id": task["id"],
            "result": "main.py already holds VALUE = 2 from the ended call; continue from it, nothing to redo."})
        self.fake.handler = self.handler
        room = (await self.create())["room"]["id"]
        await self.settle()
        self.fake.failure = None
        return room

    async def recover(self, room, *, delays=None):
        """Let the host's own continue fire once (no real waiting); returns the room afterwards."""
        def delay(attempts):
            if delays is not None:
                delays.append(attempts)
            return 0
        with patch.object(room_service, "_auto_continue_delay", delay), \
                patch.object(room_service, "_AUTO_CONTINUE_RETRY_SECONDS", 0):
            before = len(self.kinds(await self.service.read_room(room), "native_unconfirmed_calls_abandoned"))
            for _ in range(12):
                await self.service.expire_tasks()
                state = self.service._auto_continues.get(room)
                if state and state["task"] is not None:
                    await state["task"]
                await self.settle()
                now = await self.service.read_room(room)
                if len(self.kinds(now, "native_unconfirmed_calls_abandoned")) > before:
                    return now
        return await self.service.read_room(room)

    @staticmethod
    def kinds(snapshot, kind):
        return [event for event in snapshot["events"] if event["kind"] == kind]

    async def test_the_partner_whose_call_ended_checks_the_scene_read_only_then_carries_on(self):
        # Catches the 59 hours a room waited on native_side_effects_unconfirmed: a call that may have
        # changed things must not be replayed, and the room must not wait for the user either. The
        # partner whose call ended looks first, read-only and in a new session, then goes on.
        room = await self.start()
        stopped = await self.service.read_room(room)
        self.assertEqual((stopped["team"]["stop_reason"], stopped["stop_kind"]), ("native_side_effects_unconfirmed", "auto"))
        ended = [job["id"] for job in stopped["jobs"] if job["status"] == "unknown"]
        owner = next(agent for phase, agent, *_ in self.seen if phase == "work")
        self.seen.clear()
        earlier = len(self.fake.calls)
        final = await self.recover(room)
        await self.settle()
        final = await self.service.read_room(room)
        self.assertEqual(final["objective"]["status"], "complete", final["team"])
        # First the scene check: same partner, read-only, a session of its own; then its ordinary work.
        self.assertEqual(self.seen[0], ("work", owner, "read_only", True, True))
        self.assertEqual(self.seen[1][:4], ("work", owner, "full_access", False))
        self.assertIn("native_side_effects_unconfirmed", self.inspection_prompts[0])
        self.assertIn("whether the next work call should continue from what is there or redo", self.inspection_prompts[0])
        # The note the ended call left outside its task is shown as found, not held against the check.
        self.assertIn("already in your working copy: scratch.txt.", self.inspection_prompts[0])
        self.assertIn("Inspection note (data, not permission): main.py already holds VALUE = 2", self.work_prompts[0])
        self.assertEqual(len(ended), 1)
        self.assertFalse(any(call["context"]["job"]["id"] in ended for call in self.fake.calls[earlier:]), "an ended call was replayed")
        checked = self.kinds(final, "native_partial_inspected")
        self.assertEqual([(event["sender"], event["outcome"]) for event in checked], [(owner, "complete")])
        self.assertEqual(self.kinds(final, "objective_decision_required"), [])

    async def test_only_a_question_the_partner_puts_to_the_user_stops_the_room(self):
        # Catches a scene check that cannot hand the decision to the user when only the user can make
        # it (say, whether a push the ended call may have made should stay).
        question = "The ended call may have pushed a branch. Keep it or should I undo it?"
        room = await self.start(inspection=lambda task: {"type": "block", "task_id": task["id"], "cause": "user_decision",
                                                         "reason": question})
        await self.recover(room)
        await self.settle()
        waiting = await self.service.read_room(room)
        self.assertEqual(waiting["objective"]["status"], "needs_user", waiting["team"])
        self.assertIsNone(waiting["stop_kind"])
        task = waiting["team"]["tasks"][0]
        self.assertEqual((task["status"], task["block_cause"], task["blocked_reason"]), ("blocked", "user_decision", question))
        self.assertEqual([entry[:4] for entry in self.seen if entry[0] == "work"][-1][3], True, "no work after the question")

    async def test_the_same_scene_is_recovered_three_times_with_growing_pauses_then_waits_for_the_user(self):
        # Catches an unbounded loop: each automatic recovery is a new run of real calls. The same
        # scene gets three, each after a longer pause (counted per scene, not per board state),
        # and then the room says why it stopped instead of promising to continue.
        room = await self.start(failing=99)
        delays = []
        for attempt in (1, 2, 3):
            recovered = await self.recover(room, delays=delays)
            await self.settle()
            self.assertEqual(len(self.kinds(recovered, "native_unconfirmed_calls_abandoned")), attempt)
        self.assertEqual(delays, [0, 1, 2], "the pause grows with each recovery of this scene")
        spent = await self.service.read_room(room)
        self.assertEqual(spent["team"]["stop_reason"], "native_side_effects_unconfirmed")
        self.assertIsNone(spent["stop_kind"])
        self.assertEqual(spent["auto_recovery"], {"code": "native_side_effects_unconfirmed", "attempts": 3, "limit": 3,
                                                  "spent": True})
        again = await self.recover(room)
        self.assertEqual(len(self.kinds(again, "native_unconfirmed_calls_abandoned")), 3, "no fourth automatic recovery")
        self.assertTrue(again["continuation"]["can_send"], "the user can still continue it")


if __name__ == "__main__":
    unittest.main()
