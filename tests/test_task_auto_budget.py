"""Automatic retries on one task share one count, and the count has an end.

Every automatic try the host makes on a task (continuing a stop it caused,
reopening its block, retrying or handing over its failed call, asking for a
corrected reply) counts against that task until the user speaks. A stop without
a task uses its stop code as the same kind of scope. The pause before the next
try grows with that count, whatever else changed on the board meanwhile; after
six tries the host stops trying and the room says why.

Fictional project, real SQLite and the real job loop; only the native transport
is synthetic (see test_task_pool).
"""
import json
from unittest.mock import patch

from local_agent_coordinator import room_service
import test_confined_call_failure as confined
import test_task_pool as pool

plan = pool.plan


class TaskAutoBudget(pool.PoolService):
    locals().update({name: None for name in dir(pool.PoolService) if name.startswith("test_")})

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.codes = ["cli_nonzero_exit", "unknown_provider_error"]   # alternate, so the stop differs each time
        self.failed = 0
        inner = self.service.native_invoke

        async def transport(agent, prompt, cwd, session_id=None, timeout=None, **options):
            context = json.loads(prompt.split("CONTEXT DATA:\n", 1)[1])
            result = await inner(agent, prompt, cwd, session_id=session_id, timeout=timeout, **options)
            if context["job"]["job_phase"] != "work":
                return result
            code = self.codes[self.failed % len(self.codes)]
            self.failed += 1
            # The call wrote its file, then died: its edits stay with its owner, nobody else takes it over.
            return {**result, "status": "failed", "failure_code": code, "text": "",
                    "native_execution": {**result["native_execution"], "tool_calls": 1, "tool_results": 1,
                                         "side_effects_possible": True, "exit_code": 1}}
        self.service.native_invoke = transport

    def kinds(self, state, kind):
        return [event for event in state["events"] if event["kind"] == kind]

    async def continue_once(self, pauses):
        """Let the host's own continue fire once if it will (no real waiting)."""
        def delay(attempts):
            pauses.append(attempts)
            return 0
        before = len(self.kinds(await self.state(), "objective_auto_continued"))
        with patch.object(room_service, "_auto_continue_delay", delay), \
                patch.object(room_service, "_AUTO_CONTINUE_RETRY_SECONDS", 0):
            for _ in range(8):
                await self.service.expire_tasks()
                state = self.service._auto_continues.get(self.room_id)
                if state and state["task"] is not None:
                    await state["task"]
                await self.settle()
                if len(self.kinds(await self.state(), "objective_auto_continued")) > before:
                    return True
        return False

    async def test_a_task_that_keeps_failing_is_tried_six_times_with_growing_pauses_then_waits(self):
        # Catches the pause starting over whenever the stop or the board looks different (here the
        # failure code alternates), and a task retried every hour for ever: 44 hours in one room.
        self.plan = [plan("T1")]
        await self.create(["claude", "codex"])
        await self.settle()
        pauses = []
        for attempt in range(1, 7):
            self.assertTrue(await self.continue_once(pauses), attempt)
        self.assertEqual(pauses, [0, 1, 2, 3, 4, 5], "one count for the task, not one per stop code")
        state = await self.state()
        self.assertEqual(self.failed, 7)
        self.assertFalse(await self.continue_once(pauses), "no seventh automatic try")
        state = await self.state()
        self.assertEqual(self.failed, 7)
        self.assertIsNone(state["stop_kind"])
        self.assertEqual(state["auto_recovery"], {"code": state["team"]["stop_reason"], "attempts": 6, "limit": 6, "spent": True})
        self.assertTrue(state["continuation"]["can_send"], "the user can still continue it")


class StopWithoutTask(pool.PoolService):
    locals().update({name: None for name in dir(pool.PoolService) if name.startswith("test_")})

    continue_once = TaskAutoBudget.continue_once
    kinds = TaskAutoBudget.kinds

    async def test_repeated_checkpoints_without_a_task_share_the_same_six_try_limit(self):
        base = self.fake.handler

        async def handler(agent, context, cwd):
            if context["job"]["job_phase"] == "checkpoint":
                return pool.native_reply(context, [{"type": "checkpoint", "decision": "continue",
                    "summary": "The project folder is still empty.", "next_goal": "Find the project files.",
                    "scope_reference": context["objective"]["scope_reference"], "question": None}])
            return await base(agent, context, cwd)

        self.fake.handler = handler
        self.plan = [plan("T1")]
        self.service.store.parallel_limits = lambda: {"claude": 3}
        await self.create(["claude"])
        await self.settle()
        stopped = await self.state()
        self.assertEqual(stopped["team"]["stop_reason"], "objective_no_progress")
        self.assertIsNone(stopped["auto_recovery"])

        pauses = []
        for attempt in range(1, 7):
            self.assertTrue(await self.continue_once(pauses), attempt)
        self.assertFalse(await self.continue_once(pauses), "no seventh automatic try without a task")
        state = await self.state()
        self.assertIsNone(state["stop_kind"])
        self.assertEqual(state["auto_recovery"], {"code": "objective_no_progress", "attempts": 6, "limit": 6, "spent": True})
        tries = [event for event in self.kinds(state, "auto_attempt") if event["scope"] == "stop:objective_no_progress"]
        self.assertEqual([event["action"] for event in tries], ["continue"] * 6)
        self.assertTrue(state["continuation"]["can_send"], "the user can still continue it")


class SharedCount(confined.ConfinedCallFailure):
    locals().update({name: None for name in dir(confined.ConfinedCallFailure) if name.startswith("test_")})

    continue_once = TaskAutoBudget.continue_once

    async def test_retries_in_place_and_the_hosts_continues_share_one_count(self):
        # Catches each reopen of the task (a new assignment) starting its in-place retries over, so
        # a task whose call dies every time was retried for ever: here two retries in place while
        # the other partner works, then the host's own continues, seven calls in all.
        self.plan = [plan("T1"), plan("T2")]
        self.fail_calls("work", "T1", times=99)

        async def until_t1_blocked():
            return (await self.statuses()).get("T1") == "blocked"
        self.holds["T2"] = until_t1_blocked
        await self.create(["claude", "codex"])
        await self.settle()
        pauses = []
        for _ in range(12):
            if not await self.continue_once(pauses):
                break
        state = await self.state()
        self.assertEqual(len(self.failed), 7, "the first call and six automatic tries")
        tries = [event["action"] for event in self.kinds(state, "auto_attempt") if event["scope"] == "task:T1"]
        self.assertEqual(len(tries), 6)
        self.assertEqual(tries[:2], ["confined_retry", "confined_retry"])
        self.assertTrue(set(tries[2:]) <= {"reopen", "continue", "confined_retry"}, tries)
        self.assertIsNone(state["stop_kind"])
        self.assertEqual((state["auto_recovery"] or {}).get("attempts"), 6)
        self.assertEqual(self.work_jobs(state, "T2"), [("completed", None)])


if __name__ == "__main__":
    import unittest
    unittest.main()
