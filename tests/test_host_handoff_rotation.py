"""Partners whose schema has no handoff field (Codex, Kimi) also move to a fresh session.

Claude writes its own record (test_round_handoff). The others cannot, so the
host writes one from the task board and moves them only between tasks or
rounds, once the session has grown large. Real SQLite and private trees; only
the native transport is synthetic, reporting sizes the way each tool does:
Codex and Kimi say how large the context is after a call (read from their
own session files), and Codex's token counts are running totals per session.
The rooms here use Codex; Kimi takes the same path (any adapter but Claude),
and its size reading is tested in test_session_context.
"""
import asyncio
import json
import unittest
from unittest.mock import patch
from uuid import uuid4

from local_agent_coordinator import round_handoff
from tests import test_native_room_service as native
from tests import test_round_handoff as handoff_tests

GOAL = "Update the existing value and preserve notes."
NOTE = ("The host wrote this record from the task board when it moved this partner to a new session; what the "
        "earlier session read, ran or decided without putting it in a task result is not in it.")


class HostHandoffRotation(unittest.IsolatedAsyncioTestCase):
    settle = native.NativeRoomServiceTests.settle
    asyncTearDown = native.NativeRoomServiceTests.asyncTearDown
    handler = handoff_tests.TaskHandoffService.handler
    with_record = handoff_tests.TaskHandoffService.with_record
    calls = handoff_tests.TaskHandoffService.calls
    work_calls = handoff_tests.TaskHandoffService.work_calls
    events = handoff_tests.TaskHandoffService.events

    async def create(self, participants):
        return await self.service.create_room(GOAL, participants[0], str(uuid4()), mode="native_project",
            project_id=self.registration["project"]["id"], participants=participants, work_mode="build",
            runtime_settings={"permission": "full_access", "members": {}}, execution_policy={"mode": "autonomous"})

    async def asyncSetUp(self):
        await native.NativeRoomServiceTests.asyncSetUp(self)
        native.planned_owners(self.service)
        self.fake.handler = self.handler
        self.task_ids = ["T1", "T2"]
        self.handoff_on, self.handoff_value, self.reject_once, self.record_once = set(), None, set(), set()
        self.independent = False
        # What a call says about its session afterwards: context_tokens as read from the tool's own session file.
        self.report = lambda agent, phase, task_id: {"context_tokens": 20_000 if phase in {"plan", "coordinate"} else 160_000}
        # Tokens one call reads and writes; reported as running totals per session, the way Codex does.
        self.spent = None
        totals = {}
        invoke = self.service.native_invoke

        async def reporting(agent, prompt, cwd, session_id=None, **options):
            result = await invoke(agent, prompt, cwd, session_id=session_id, **options)
            context = json.loads(prompt.split("CONTEXT DATA:\n", 1)[1])
            phase, task_id = context["job"]["job_phase"], (context.get("task") or {}).get("id")
            result.update(self.report(agent, phase, task_id) or {})
            if self.spent is not None:
                read, written = self.spent(agent, phase, task_id)
                before = totals.get(result["session_id"], (0, 0))
                totals[result["session_id"]] = (before[0] + read, before[1] + written)
                result["usage"] = {"input_tokens": totals[result["session_id"]][0],
                                   "cached_input_tokens": totals[result["session_id"]][0] // 2,
                                   "output_tokens": totals[result["session_id"]][1]}
            return result
        self.service.native_invoke = reporting

    async def run_room(self, participants=("codex",)):
        created = await self.create(list(participants))
        await self.settle()
        state = await self.service.read_room(created["room"]["id"])
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        return state

    def rotations(self, state):
        return [(event["provider"], event["scope"]) for event in self.events(state, "partner_session_rotated")]

    async def test_codex_moves_to_a_new_session_between_tasks_with_a_record_the_host_wrote(self):
        # Catches the measured cost: Codex sessions were never replaced, so one session read ~160M tokens a day.
        state = await self.run_room()
        self.assertEqual(self.rotations(state), [("codex", "task")])
        first, second = self.calls("work", "T1", "codex")[0], self.calls("work", "T2", "codex")[0]
        self.assertIsNotNone(first["session_id"])
        self.assertIsNone(second["session_id"], "the next task starts in a new session")
        self.assertEqual(second["context"]["round_handoff"], {
            "source_run_id": state["current_run"]["id"], "goal": GOAL,
            "done": ['T1 "Deliver T1" (self_checked): Updated the file.'],
            "decisions": [], "unverified": [NOTE], "key_files": ["T1.py"]})
        self.assertIn("previous round or task left", second["prompt"])
        recorded = self.events(state, "task_handoff_recorded")
        self.assertEqual([(event["provider"], event["written_by"], event["context_tokens"]) for event in recorded],
                         [("codex", "host", 160_000)])
        # Mid-task the session stays: the review of T2 resumes the session that did T2.
        review = self.calls("review", "T2", "codex")[0]
        self.assertIsNotNone(review["session_id"])
        self.assertNotEqual(review["session_id"], first["session_id"])
        self.assertNotIn("round_handoff", review["context"])
        checkpoint = self.calls("checkpoint", agent="codex")[0]
        self.assertEqual(checkpoint["session_id"], review["session_id"], "a checkpoint never starts a new session")

    async def test_threshold_is_the_exact_boundary(self):
        # Catches an off-by-one in the size at which a session is replaced.
        for tokens, expected in ((149_999, []), (150_000, [("codex", "task")])):
            with self.subTest(tokens=tokens):
                await native.NativeRoomServiceTests.asyncTearDown(self)
                await self.asyncSetUp()
                self.report = lambda agent, phase, task_id: {"context_tokens": 20_000 if phase == "plan" else tokens}
                self.assertEqual(self.rotations(await self.run_room()), expected)

    async def test_rework_of_a_task_keeps_the_session_that_did_it(self):
        # Catches a correction being made by a session that no longer remembers the attempt it corrects.
        self.reject_once = {"T1"}
        state = await self.run_room()
        attempts = self.calls("work", "T1", "codex")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[1]["session_id"], attempts[0]["session_id"])
        self.assertEqual(self.rotations(state), [("codex", "task")])
        self.assertIsNone(self.calls("work", "T2", "codex")[0]["session_id"])

    async def test_a_reviewer_moves_before_a_task_it_has_not_seen_and_claude_keeps_its_own_rule(self):
        # Catches a reviewer's session growing with every review, and the host record replacing Claude's own.
        self.report = lambda agent, phase, task_id: ({"context_tokens": 160_000} if agent == "codex" and phase == "review" else {})
        state = await self.run_room(participants=("claude", "codex"))
        reviews = self.calls("review", agent="codex")
        self.assertEqual([call["context"]["task"]["id"] for call in reviews], ["T1", "T2"])
        self.assertIsNotNone(reviews[0]["session_id"])
        self.assertIsNone(reviews[1]["session_id"])
        self.assertEqual(reviews[1]["context"]["round_handoff"]["done"], ['T1 "Deliver T1" (accepted, reviewed): Updated the file.'])
        self.assertEqual(reviews[1]["context"]["round_handoff"]["key_files"], [])
        self.assertEqual(self.rotations(state), [("codex", "task")])
        self.assertTrue(all(call["session_id"] for call in self.calls("work", agent="claude")))

    async def test_running_totals_are_read_as_what_each_call_added(self):
        # Catches a session's running total being taken for its size: 300,000 read over three calls is not
        # a 300,000-token context, while one call that read 160,000 is.
        self.report = lambda agent, phase, task_id: {}
        self.spent = lambda agent, phase, task_id: (100_000, 1_000)
        state = await self.run_room()
        self.assertEqual(self.rotations(state), [])
        await native.NativeRoomServiceTests.asyncTearDown(self)
        await self.asyncSetUp()
        self.report = lambda agent, phase, task_id: {}
        self.spent = lambda agent, phase, task_id: (20_000, 500) if phase == "plan" else (160_000, 1_000)
        state = await self.run_room()
        self.assertEqual(self.rotations(state), [("codex", "task")])

    async def test_a_partner_that_reports_nothing_moves_after_many_calls(self):
        # Catches a session that reports no size growing for ever.
        self.report = lambda agent, phase, task_id: {}
        with patch.object(round_handoff, "HOST_HANDOFF_ROTATION_CALLS", 3):
            state = await self.run_room()
        self.assertEqual(self.rotations(state), [("codex", "task")])
        self.assertIsNone(self.calls("work", "T2", "codex")[0]["session_id"])
        self.assertIsNone(self.events(state, "task_handoff_recorded")[0]["context_tokens"])
        await native.NativeRoomServiceTests.asyncTearDown(self)
        await self.asyncSetUp()
        self.report = lambda agent, phase, task_id: {}
        with patch.object(round_handoff, "HOST_HANDOFF_ROTATION_CALLS", 4):
            self.assertEqual(self.rotations(await self.run_room()), [])

    async def test_planning_in_the_middle_of_a_round_keeps_the_session_that_made_the_plan(self):
        # Catches the session being replaced between the plan and a later planning call of the same round,
        # which loses why the plan is so. Nobody confirms a plan any more, so such a call comes only when the
        # host asks a partner that already planned to coordinate again (a board left without a task list,
        # TeamStore._coordinate; a coordination resumed after a recovery). The host's ask is queued here,
        # through the store, once Codex's plan has ended and while Claude works on T1.
        # With a partner, Codex plans, is asked to coordinate, then reviews.
        sizes = {"plan": 160_000, "coordinate": 165_000}
        self.report = lambda agent, phase, task_id: ({"context_tokens": sizes.get(phase, 20_000)} if agent == "codex" else {})
        original, asked = self.fake.handler, []

        async def handler(agent, context, cwd):
            if (agent, context["job"]["job_phase"]) == ("claude", "work") and not asked:
                for _ in range(500):  # Codex's plan may still be ending: the host asks only a partner with no call out
                    with self.service.store._connection(write=True) as db:
                        room_id = db.execute("SELECT room_id FROM jobs WHERE id=?", (context["job"]["id"],)).fetchone()[0]
                        if self.service.store._team._queue(db, room_id, "codex", "coordinate",
                                                           text="Coordinate the current board again."):
                            asked.append(room_id)
                            break
                    await asyncio.sleep(0.01)
            return original(agent, context, cwd)
        self.fake.handler = handler
        state = await self.run_room(participants=("claude", "codex"))
        plan, coordinate = self.calls("plan", agent="codex")[0], self.calls("coordinate", agent="codex")[0]
        self.assertIsNone(plan["session_id"])
        self.assertIsNotNone(coordinate["session_id"])
        self.assertNotIn("round_handoff", coordinate["context"])
        # The first task it then takes up is the boundary.
        review = self.calls("review", "T1", "codex")[0]
        self.assertIsNone(review["session_id"])
        self.assertEqual(review["context"]["round_handoff"]["done"], [])
        self.assertEqual(self.rotations(state), [("codex", "task")])

    async def test_the_first_call_of_a_new_round_moves_too(self):
        # Catches a large session carried into the next round, where none of its tasks are left.
        self.task_ids = ["T1"]
        # codex reviews T1 last in the first round, which leaves its session large.
        self.report = lambda agent, phase, task_id: {"context_tokens": 160_000} if (agent, phase) == ("codex", "review") else {}
        created = await self.create(["claude", "codex"])
        await self.settle()
        room_id = created["room"]["id"]
        first = await self.service.read_room(room_id)
        self.assertEqual(first["objective"]["status"], "complete", first["team"])
        self.assertEqual(self.rotations(first), [])
        before = len(self.calls(agent="codex"))
        self.task_ids = ["T2"]
        handler, assessed = self.fake.handler, []

        def continue_once(agent, context, cwd):
            # The follow-up's first assessment finds work left, so the next round plans and does T2.
            if context["job"]["job_phase"] == "checkpoint" and context["job"]["run_id"] != first["current_run"]["id"] and not assessed:
                assessed.append(agent)
                return native.native_reply(context, [{"type": "checkpoint", "decision": "continue", "summary": "The value must change again.",
                    "next_goal": "Change the value again.", "scope_reference": context["objective"]["scope_reference"], "question": None}])
            return handler(agent, context, cwd)
        self.fake.handler = continue_once
        await self.service.send_message(room_id, "Change the value again.", "all", str(uuid4()), intent="continue",
                                        binding=first["continuation"]["binding"])
        await self.settle()
        final = await self.service.read_room(room_id)
        self.assertEqual(final["objective"]["status"], "complete", final["team"])
        later = self.calls(agent="codex")[before:]
        moved = [call for call in later if call["session_id"] is None]
        self.assertEqual(len(moved), 1)
        # Its first call that plans, works or reviews; a checkpoint judges what the old session remembers.
        eligible = [call for call in later if call["context"]["job"]["job_phase"] in {"plan", "coordinate", "work", "review"}]
        self.assertIs(moved[0], eligible[0], "the round's first codex call starts fresh")
        self.assertEqual(moved[0]["context"]["round_handoff"]["source_run_id"], first["current_run"]["id"])
        self.assertEqual(moved[0]["context"]["round_handoff"]["done"], ['T1 "Deliver T1" (accepted, reviewed): Updated the file.'])
        self.assertEqual(self.rotations(final), [("codex", "round")])


class Estimate(unittest.TestCase):
    def test_what_each_tool_reports_becomes_one_size(self):
        estimate = round_handoff.session_context_estimate
        # Read from the tool's own session file: taken as it is.
        self.assertEqual(estimate({"context_tokens": 43_200, "values": {"input_tokens": 9_000_000}}, None, cumulative=True), 43_200)
        # Claude's own counts: the last request's context.
        self.assertEqual(estimate({"values": {"input_tokens": 1, "cache_read_input_tokens": 2, "cache_creation_input_tokens": 3}}, None), 6)
        # A running total: what the call added since the previous report in the same session.
        self.assertEqual(estimate({"values": {"input_tokens": 300_000, "output_tokens": 3_000}},
                                  {"values": {"input_tokens": 200_000, "output_tokens": 2_000}}, cumulative=True), 101_000)
        self.assertIsNone(estimate({"values": {"input_tokens": 300_000, "output_tokens": 3_000}}, None, cumulative=True))
        self.assertIsNone(estimate({"values": {"input_tokens": 100, "output_tokens": 3_000}},
                                   {"values": {"input_tokens": 200, "output_tokens": 2_000}}, cumulative=True))
        self.assertIsNone(estimate(None, None))


if __name__ == "__main__":
    unittest.main()
