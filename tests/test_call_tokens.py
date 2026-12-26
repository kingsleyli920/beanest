"""What each call and each delivered task cost, in tokens, when a tool reports running totals.

Codex reports a session's running totals on every call. A call's own cost is
the difference from the last report of the same session; a new session starts
from zero. Claude reports each call by itself. Real SQLite, private trees and
the room's own job loop; only the native transport is synthetic, reporting
tokens the way each tool does.
"""
import json
import unittest
from uuid import uuid4

from tests import test_native_room_service as native
from tests import test_round_handoff as handoff_tests
from local_agent_coordinator import workload
from local_agent_coordinator.parallel_sessions import partner_of

GOAL = "Update the existing value and preserve notes."


class CallTokens(unittest.IsolatedAsyncioTestCase):
    settle = native.NativeRoomServiceTests.settle
    asyncTearDown = native.NativeRoomServiceTests.asyncTearDown
    handler = handoff_tests.TaskHandoffService.handler
    with_record = handoff_tests.TaskHandoffService.with_record
    calls = handoff_tests.TaskHandoffService.calls
    work_calls = handoff_tests.TaskHandoffService.work_calls
    events = handoff_tests.TaskHandoffService.events

    async def asyncSetUp(self):
        await native.NativeRoomServiceTests.asyncSetUp(self)
        native.planned_owners(self.service)
        self.service.store.parallel_limits = lambda: {"claude": 3, "codex": 3}  # a fresh session reviews when one partner is alone
        self.fake.handler = self.handler
        self.task_ids = ["T1", "T2"]
        self.handoff_on, self.handoff_value, self.reject_once, self.record_once = set(), None, set(), set()
        self.independent = False
        # Tokens one Codex call reads (half of them from cache) and writes, by phase and task.
        self.spent = lambda phase, task_id: (0, 0)
        self.silent = set()        # (phase, task_id) whose first call's result carries no usage
        self.extra = lambda agent, phase, task_id: {}
        self.claude_usage = lambda phase, task_id: None
        totals = {}
        invoke = self.service.native_invoke

        async def reporting(agent, prompt, cwd, session_id=None, **options):
            result = await invoke(agent, prompt, cwd, session_id=session_id, **options)
            context = json.loads(prompt.split("CONTEXT DATA:\n", 1)[1])
            phase, task_id = context["job"]["job_phase"], (context.get("task") or {}).get("id")
            result.update(self.extra(agent, phase, task_id))
            if agent == "codex":
                read, written = self.spent(phase, task_id)
                before = totals.get(result["session_id"], (0, 0))
                totals[result["session_id"]] = (before[0] + read, before[1] + written)
                # The tool spent the tokens either way; only the report is missing.
                if (phase, task_id) in self.silent:
                    self.silent.discard((phase, task_id))
                else:
                    result["usage"] = {"input_tokens": totals[result["session_id"]][0],
                                       "cached_input_tokens": totals[result["session_id"]][0] // 2,
                                       "output_tokens": totals[result["session_id"]][1]}
            elif self.claude_usage(phase, task_id) is not None:
                result["usage"] = self.claude_usage(phase, task_id)
            return result
        self.service.native_invoke = reporting

    async def run_room(self, participants=("codex",)):
        created = await self.service.create_room(GOAL, participants[0], str(uuid4()), mode="native_project",
            project_id=self.registration["project"]["id"], participants=list(participants), work_mode="build",
            runtime_settings={"permission": "full_access", "members": {}}, execution_policy={"mode": "autonomous"})
        await self.settle()
        state = await self.service.read_room(created["room"]["id"])
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        return state

    def call_tokens(self, state, provider="codex"):
        return [event["usage"].get("call_tokens", "absent") for event in self.events(state, "usage") if partner_of(event["sender"]) == provider]

    def task_tokens(self, state):
        return {task["id"]: task.get("tokens") for task in state["collaboration"]["tasks"]}

    def load(self, state):
        """The round's ledger row for Codex: the workload split reads it."""
        with self.service.store._connection() as db:
            row = db.execute("SELECT points,calls,reported FROM partner_load WHERE room_id=? AND run_id=? AND provider='codex'",
                             (state["room"]["id"], state["current_run"]["id"])).fetchone()
        return dict(row)

    async def test_running_totals_become_what_each_call_and_each_task_cost(self):
        # Catches a session's running total being counted as one call's cost, or a task's cost missing a call.
        spent = {("plan", None): (20_000, 500), ("work", "T1"): (30_000, 1_000), ("review", "T1"): (8_000, 300),
                 ("work", "T2"): (40_000, 2_000), ("review", "T2"): (6_000, 100)}
        self.spent = lambda phase, task_id: spent.get((phase, task_id), (2_000, 50))
        state = await self.run_room()
        phases = [(call["context"]["job"]["job_phase"], (call["context"].get("task") or {}).get("id")) for call in self.fake.calls]
        self.assertEqual(phases[:5], [("plan", None), ("work", "T1"), ("review", "T1"), ("work", "T2"), ("review", "T2")])
        self.assertEqual(self.call_tokens(state)[:5], [
            {"input": 10_000, "output": 500, "cache_read": 10_000, "cache_write": 0},
            {"input": 15_000, "output": 1_000, "cache_read": 15_000, "cache_write": 0},
            {"input": 4_000, "output": 300, "cache_read": 4_000, "cache_write": 0},
            {"input": 20_000, "output": 2_000, "cache_read": 20_000, "cache_write": 0},
            {"input": 3_000, "output": 100, "cache_read": 3_000, "cache_write": 0}])
        self.assertEqual(self.task_tokens(state), {
            "T1": {"input": 19_000, "output": 1_300, "cache_read": 19_000, "cache_write": 0, "calls": 2, "unreported": 0},
            "T2": {"input": 23_000, "output": 2_100, "cache_read": 23_000, "cache_write": 0, "calls": 2, "unreported": 0}})

    async def test_a_call_that_reported_nothing_does_not_lose_the_next_calls_cost(self):
        # Catches the next call's running total being dropped (counted as an average call) after a call
        # without usage, so a day of Codex work showed as a handful of calls' worth.
        self.spent = lambda phase, task_id: (10_000, 100)
        # The silent call and the rework after it share a session; the review has one of its own.
        self.silent = {("work", "T1")}
        self.reject_once = {"T1"}
        state = await self.run_room()
        reported = self.call_tokens(state)
        # plan, (work T1 says nothing), review T1 in its own session, rework T1: the difference covers both
        # work calls; the second review reads its own total.
        self.assertEqual(reported[:4], [
            {"input": 5_000, "output": 100, "cache_read": 5_000, "cache_write": 0},
            {"input": 5_000, "output": 100, "cache_read": 5_000, "cache_write": 0},
            {"input": 10_000, "output": 200, "cache_read": 10_000, "cache_write": 0},
            {"input": 5_000, "output": 100, "cache_read": 5_000, "cache_write": 0}])
        calls = len(self.calls(agent="codex"))
        total_read, total_written = 10_000 * calls, 100 * calls
        # Every token the session spent is counted once: input 1, output 5, cache read 0.1 per token.
        load = self.load(state)
        self.assertEqual(load["reported"], calls - 1)
        self.assertAlmostEqual(load["points"], total_read / 2 + total_written * 5 + total_read / 2 * 0.1)
        self.assertEqual(self.task_tokens(state)["T1"]["unreported"], 1)

    async def test_a_new_session_counts_from_zero(self):
        # Catches the first call of a moved session being read against the old session's totals.
        self.spent = lambda phase, task_id: (60_000, 1_000)
        # T1 finished, so T2 starts a new session (test_host_handoff_rotation).
        state = await self.run_room()
        second = self.calls("work", "T2", "codex")[0]
        self.assertIsNone(second["session_id"])
        index = [call["context"]["job"]["job_phase"] + str((call["context"].get("task") or {}).get("id"))
                 for call in self.calls(agent="codex")].index("workT2")
        self.assertEqual(self.call_tokens(state)[index], {"input": 30_000, "output": 1_000, "cache_read": 30_000, "cache_write": 0})

    async def test_claude_reports_each_call_by_itself(self):
        # Catches Claude's per-call counts being differenced as if they were running totals.
        per_call = {"input_tokens": 1_000, "cache_read_input_tokens": 30_000, "cache_creation_input_tokens": 4_000, "output_tokens": 500}
        self.claude_usage = lambda phase, task_id: per_call
        state = await self.run_room(participants=("claude",))
        self.assertTrue(all(tokens == {"input": 1_000, "output": 500, "cache_read": 30_000, "cache_write": 4_000}
                            for tokens in self.call_tokens(state, "claude")))
        self.assertEqual(self.task_tokens(state)["T1"],
                         {"input": 2_000, "output": 1_000, "cache_read": 60_000, "cache_write": 8_000, "calls": 2, "unreported": 0})


class CountsFromTheRecordedCall(unittest.TestCase):
    def test_a_recorded_call_cost_is_taken_as_it_is(self):
        # Catches the ledger differencing again what the room already turned into one call's cost.
        usage = {"values": {"input_tokens": 500_000, "cached_input_tokens": 250_000, "output_tokens": 9_000},
                 "call_tokens": {"input": 1_000, "output": 100, "cache_read": 2_000, "cache_write": 0}}
        self.assertEqual(workload.token_counts("codex", usage, previous=None, resumed=True),
                         {"input": 1_000, "output": 100, "cache_read": 2_000, "cache_write": 0})
        self.assertEqual(workload.usage_points("codex", usage, resumed=True), 1_000 + 500 + 200)
        self.assertIsNone(workload.token_counts("codex", {**usage, "call_tokens": None}, resumed=False))


if __name__ == "__main__":
    unittest.main()
