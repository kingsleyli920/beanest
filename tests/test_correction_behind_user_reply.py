"""A refused reply is corrected even when a reply to the user is already waiting.

The user writes to everyone while one partner is mid-task. The message queues a
reply for that partner behind its running call. When the call's own result is
then refused for a slip the partner can correct, the correction waits its turn
behind that reply; the finished work is not thrown out as a blocked task.

Fictional project, real SQLite and the real job loop; only the native transport
is synthetic (see test_task_pool).
"""
from uuid import uuid4

import test_task_pool as pool
from test_native_room_service import native_reply, proposal

plan = pool.plan


class CorrectionBehindUserReply(pool.PoolService):
    # The pool's own cases run in test_task_pool; here only the case below.
    locals().update({name: None for name in dir(pool.PoolService) if name.startswith("test_")})

    async def handler(self, agent, context, cwd):
        member, phase, task = context["self"], context["job"]["job_phase"], context["task"]
        self.calls.append((member, phase, task["id"] if task else None))
        reply = await super().handler(agent, context, cwd)
        if phase == "user" and member == "codex":
            # Codex answers the user first and adds the new work to the board.
            return native_reply(context, [proposal("N1", paths=["N1.py"])])
        if phase == "work" and (member, task["id"]) == ("claude", "T1") and self.works.count(("claude", "T1")) == 1:
            # Claude's call began before that, so its own version of the new work comes too late.
            return native_reply(context, [{"type": "complete", "task_id": "T1", "result": "Written."},
                                          proposal("N2", paths=["N2.py"])])
        return reply

    async def test_finished_work_with_an_outdated_plan_is_sent_back_not_blocked(self):
        # Catches: the partner's queued reply to the user counted as "busy", no correction was
        # queued, and T1 stayed blocked with its finished files (Nine Candles room, 2026-12-27).
        self.calls, asked = [], []
        self.plan = [plan("T1")]

        async def codex_added_the_work():
            if not asked:
                asked.append(True)
                await self.service.send_message(self.room_id, "Also add the new part.", "all", str(uuid4()))
            return "N1" in await self.statuses()
        self.holds["T1"] = codex_added_the_work
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()

        refused = [event for event in state["events"] if event["kind"] == "native_submission_rejected"]
        self.assertEqual([event["task_id"] for event in refused], ["T1"], "the case under test did happen")
        corrections = [event for event in state["events"] if event["kind"] == "format_correction_queued"]
        self.assertEqual([event["code"] for event in corrections], ["team_plan_adjusted_meanwhile"])
        self.assertEqual([event for event in state["events"] if event["kind"] == "native_response_blocked"], [])
        self.assertEqual({task["id"]: task["status"] for task in state["team"]["tasks"]},
                         {"T1": "accepted", "N1": "accepted"})
        # The user's message was there first, so it is answered first.
        claude = [(phase, task_id) for member, phase, task_id in self.calls if member == "claude"]
        first = claude.index(("work", "T1"))
        self.assertEqual(claude[first:first + 3], [("work", "T1"), ("user", None), ("work", "T1")])
        self.assertEqual(state["objective"]["status"], "complete")
