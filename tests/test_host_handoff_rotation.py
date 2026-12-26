"""Partners whose schema has no handoff field (Codex, Kimi) move to a new session at the same milestones.

Claude writes its own record (test_round_handoff, test_milestone_handoff). The
others cannot, so the host writes one from the task board when the session
moves: at the first call about a task it has not touched once it has finished
one, and at its first call of a new round. No size is read. Real SQLite and
private trees; only the native transport is synthetic. The rooms here use
Codex; Kimi takes the same path (any adapter without the handoff field).
"""
import asyncio
import unittest
from uuid import uuid4

from tests import test_native_room_service as native
from tests import test_round_handoff as handoff_tests

GOAL = "Update the existing value and preserve notes."
NOTE = ("The host wrote this record from the task board when this partner moved to a new session; what the "
        "earlier session read, ran or decided without putting it in a task result is not in it, but is in that "
        "session's own log where context.earlier_session_log names one.")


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
        self.service.store.parallel_limits = lambda: {"claude": 3, "codex": 3}  # a fresh session reviews when one partner is alone
        self.fake.handler = self.handler
        self.task_ids = ["T1", "T2"]
        self.handoff_on, self.handoff_value, self.reject_once, self.record_once = set(), None, set(), set()
        self.independent = False
        # What a call says about its session afterwards: a small context, as read from the tool's own session
        # file. No decision may read it.
        invoke = self.service.native_invoke

        async def reporting(agent, prompt, cwd, session_id=None, **options):
            result = await invoke(agent, prompt, cwd, session_id=session_id, **options)
            result["context_tokens"] = 20_000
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
        # Its reviewing session moves the same way before a task it has not seen.
        self.assertEqual(self.rotations(state), [("codex", "task"), ("codex~x2", "task")])
        first, second = self.calls("work", "T1", "codex")[0], self.calls("work", "T2", "codex")[0]
        self.assertIsNotNone(first["session_id"])
        self.assertIsNone(second["session_id"], "the next task starts in a new session")
        self.assertEqual(second["context"]["round_handoff"], {
            "source_run_id": state["current_run"]["id"], "goal": GOAL,
            "done": ['T1 "Deliver T1" (accepted): Updated the file.'],
            "decisions": [], "unverified": [NOTE], "key_files": ["T1.py"]})
        self.assertIn("the record the earlier session left when it finished its last task or round", second["prompt"])
        recorded = self.events(state, "task_handoff_recorded")
        self.assertEqual([(event["provider"], event["written_by"]) for event in recorded], [("codex", "host"), ("codex~x2", "host")])
        # Never the session that did the work.
        reviews = [self.calls("review", task, "codex")[0]["session_id"] for task in ("T1", "T2")]
        self.assertEqual(reviews, [None, None], "each review starts fresh")
        checkpoint = self.calls("checkpoint", agent="codex")[0]
        self.assertIsNotNone(checkpoint["session_id"], "a checkpoint never starts a new session")
        self.assertNotEqual(checkpoint["session_id"], first["session_id"])

    async def test_rework_of_a_task_keeps_the_session_that_did_it(self):
        # Catches a correction being made by a session that no longer remembers the attempt it corrects.
        self.reject_once = {"T1"}
        state = await self.run_room()
        attempts = self.calls("work", "T1", "codex")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[1]["session_id"], attempts[0]["session_id"])
        self.assertEqual(self.rotations(state), [("codex", "task"), ("codex~x2", "task")])
        self.assertIsNone(self.calls("work", "T2", "codex")[0]["session_id"])

    async def test_a_reviewer_moves_before_a_task_it_has_not_seen(self):
        # Catches a reviewer's session growing with every review, and Claude, which left no record here, being
        # kept on its old session instead of getting one the host writes.
        state = await self.run_room(participants=("claude", "codex"))
        reviews = self.calls("review", agent="codex")
        self.assertEqual([call["context"]["task"]["id"] for call in reviews], ["T1", "T2"])
        self.assertIsNotNone(reviews[0]["session_id"])
        self.assertIsNone(reviews[1]["session_id"])
        self.assertEqual(reviews[1]["context"]["round_handoff"]["done"], ['T1 "Deliver T1" (accepted, reviewed): Updated the file.'])
        self.assertEqual(reviews[1]["context"]["round_handoff"]["key_files"], [])
        self.assertEqual(self.rotations(state), [("claude", "task"), ("codex", "task")])
        claude_t2 = self.calls("work", "T2", "claude")[0]
        self.assertIsNone(claude_t2["session_id"])
        self.assertEqual(claude_t2["context"]["round_handoff"]["unverified"], [NOTE])

    async def test_planning_in_the_middle_of_a_round_keeps_the_session_that_made_the_plan(self):
        # Catches the session being replaced between the plan and a later planning call of the same round,
        # which loses why the plan is so. Nobody confirms a plan any more, so such a call comes only when the
        # host asks a partner that already planned to coordinate again (a board left without a task list,
        # TeamStore._coordinate; a coordination resumed after a recovery). The host's ask is queued here,
        # through the store, once Codex's plan has ended and while Claude works on T1.
        # With a partner, Codex plans, is asked to coordinate, then reviews.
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
        # Planning is no milestone: the first task it then takes up goes on in the same session, and the
        # next one, after that review accepted T1, is the boundary.
        review_t1, review_t2 = self.calls("review", "T1", "codex")[0], self.calls("review", "T2", "codex")[0]
        self.assertEqual(review_t1["session_id"], coordinate["session_id"])
        self.assertNotIn("round_handoff", review_t1["context"])
        self.assertIsNone(review_t2["session_id"])
        self.assertEqual(self.rotations(state), [("claude", "task"), ("codex", "task")])

    async def test_the_first_call_of_a_new_round_moves_too(self):
        # Catches a session carried into the next round, where none of its tasks are left.
        self.task_ids = ["T1"]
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
        # Its first call of the round, whatever it is about: the round itself is the boundary.
        self.assertIs(moved[0], later[0], "the round's first codex call starts fresh")
        self.assertEqual(moved[0]["context"]["round_handoff"]["source_run_id"], first["current_run"]["id"])
        self.assertEqual(moved[0]["context"]["round_handoff"]["done"], ['T1 "Deliver T1" (accepted, reviewed): Updated the file.'])
        # Claude moves at the follow-up, and again when its assessment's continue opens the next stage; Codex's
        # new session has finished nothing by then, so it goes on.
        self.assertEqual(self.rotations(final), [("claude", "round"), ("codex", "round"), ("claude", "round")])


if __name__ == "__main__":
    unittest.main()
