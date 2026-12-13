"""A partner that needs the user asks one plain question with a few options, and the user picks one on the task's card.

Real SQLite task boards for the rules (as test_answer_blocked_task); the real room
service through its job loop, and behind real HTTP, for the whole path. Only the
partners' replies are synthetic, written the way their CLIs return them.
"""
import asyncio
import json
import threading
import time
import unittest
from uuid import uuid4

from local_agent_coordinator.objective_store import ObjectiveStore
from local_agent_coordinator.room_service import _response
from tests import test_long_team_result_http as long_http
from tests import test_native_room_service as native
from tests import test_partner_resolved_blocks as blocks
from tests import test_task_pool as pool
from tests.test_native_room_service import native_reply
from tests.test_team_store import proposal
from tests.wait_support import scaled

QUESTION = "Keep the old export format, or switch to the new one now?"
DETAILS = ("The new format drops the two legacy columns that the nightly import still reads (import_v2.py lines 40-58). "
           "Self check only; nobody ran the import against the new file. T30 is unfinished.")
OPTIONS = [{"label": "Keep the old format", "effect": "Nothing downstream changes; the new fields wait.", "recommended": True},
           {"label": "Switch now", "effect": "The nightly import needs a fix before the next run.", "recommended": False}]
CHOSEN = ('The user answered what this task was waiting for, in the app. They chose your option "Keep the old format" '
          "(Nothing downstream changes; the new fields wait.).")


class DecisionStoreTests(blocks.PartnerResolvedBlockStoreTests):
    # The block cases run in test_partner_resolved_blocks; here only the cases below.
    locals().update({name: None for name in dir(blocks.PartnerResolvedBlockStoreTests) if name.startswith("test_")})

    def asking(self, block):
        """Claude's task asks the user while codex's task is still being worked on."""
        room = self.plan(paths=True)
        peer, main = self.store.claim(room, "codex"), self.store.claim(room, "claude")
        self.finish(main, [{"type": "block", "task_id": "main", **block}])
        return room, peer

    def run_id(self, room):
        return self.store.snapshot(room)["current_run"]["id"]

    def test_the_question_and_its_options_are_kept_apart_from_the_background(self):
        # Catches the real card: a wall of internal notes under "等你决定" that never said what the user should decide.
        room, _ = self.asking({"cause": "user_decision", "reason": DETAILS, "question": QUESTION, "options": OPTIONS})
        task = self.task(room, "main")
        self.assertEqual((task["status"], task["block_cause"], task["blocked_reason"]), ("blocked", "user_decision", DETAILS))
        self.assertEqual(task["block_ask"], {"question": QUESTION, "options": OPTIONS})
        blocked = self.events(room, "task_blocked")[-1]
        self.assertEqual((blocked["reason"], blocked["question"], blocked["options"]), (DETAILS, QUESTION, OPTIONS))
        # The rest of the board keeps going: nothing is put to the user as a stop.
        self.assertEqual(self.store.snapshot(room)["objective"]["status"], "running")

    def test_a_block_in_the_old_shape_is_still_accepted_and_shows_no_question_of_its_own(self):
        # Catches the host refusing what a partner on an older prompt, or a tool without the new fields, sends.
        for block in ({"cause": "user_decision", "reason": DETAILS},
                      {"cause": "permission_required", "reason": DETAILS, "question": None, "options": None}):
            with self.subTest(block=block):
                room, _ = self.asking(block)
                task = self.task(room, "main")
                self.assertEqual((task["status"], task["block_cause"], task["blocked_reason"]), ("blocked", block["cause"], DETAILS))
                self.assertNotIn("block_ask", task)
                self.assertNotIn("question", self.events(room, "task_blocked")[-1])

    def test_options_that_do_not_hold_are_dropped_and_the_question_is_kept(self):
        # Catches a whole reply refused, or a broken option shown as a button, for one option out of shape.
        junk = [{"label": "  "}, 7, {"effect": "no label"}, {"label": "Keep the old format", "effect": "again"}]
        five = [*OPTIONS, *junk, {"label": "Ask the data team", "effect": "Waits a day.", "recommended": True},
                {"label": "Drop the export", "effect": None}, {"label": "Fifth valid one", "effect": "never shown"}]
        cases = [
            # More than four: the first four that hold. A second "recommended" is not a second recommendation.
            (QUESTION, five, {"question": QUESTION, "options": [
                *OPTIONS, {"label": "Ask the data team", "effect": "Waits a day.", "recommended": False},
                {"label": "Drop the export", "effect": "", "recommended": False}]}),
            # One option is no choice: the question alone.
            (QUESTION, [OPTIONS[0], *junk], {"question": QUESTION, "options": []}),
            (QUESTION, "Keep the old format / Switch now", {"question": QUESTION, "options": []}),
            # A bare label list is read as labels.
            (QUESTION, ["Keep the old format", "Switch now"], {"question": QUESTION, "options": [
                {"label": "Keep the old format", "effect": "", "recommended": False},
                {"label": "Switch now", "effect": "", "recommended": False}]}),
            # No usable question: the options still show, under the partner's own words.
            ("   ", OPTIONS, {"question": None, "options": OPTIONS}),
            (42, OPTIONS, {"question": None, "options": OPTIONS}),
        ]
        for question, options, expected in cases:
            with self.subTest(question=question, options=options):
                room, _ = self.asking({"cause": "user_decision", "reason": DETAILS, "question": question, "options": options})
                task = self.task(room, "main")
                self.assertEqual((task["status"], task["block_cause"]), ("blocked", "user_decision"))
                self.assertEqual(task["block_ask"], expected)

    def test_a_block_the_team_handles_carries_no_question_for_the_user(self):
        # Catches a technical block's options turning into buttons the user is asked to press.
        room, _ = self.asking({"cause": "external_dependency", "reason": DETAILS, "question": QUESTION, "options": OPTIONS})
        self.assertNotIn("block_ask", self.task(room, "main"))

    def test_choosing_an_option_resumes_that_task_with_the_option_itself_and_the_users_words(self):
        # Catches the partner getting a bare letter, or nothing of what the user picked, when its task resumes.
        for words, said, help_result in (("", "Keep the old format", CHOSEN),
                                         ("Log the dropped columns.", "Keep the old format\n\nLog the dropped columns.",
                                          CHOSEN + " Their words: Log the dropped columns.")):
            with self.subTest(words=words):
                room, _ = self.asking({"cause": "user_decision", "reason": DETAILS, "question": QUESTION, "options": OPTIONS})
                self.assertTrue(self.store.answer_task(room, "pick-" + str(len(words)), run_id=self.run_id(room),
                                                       task_id="main", text=words, option="Keep the old format"))
                self.store.reconcile_team(room)
                task = self.task(room, "main")
                self.assertEqual((task["status"], task["owner"], task["block_cause"], task["blocked_reason"]),
                                 ("assigned", "claude", None, None))
                self.assertNotIn("block_ask", task)
                self.assertEqual(task["help_result"], help_result)
                again = self.store.claim(room, "claude")
                self.assertEqual((again["kind"], again["team"]["task_id"]), ("team_work", "main"))
                said_by_user = [event["text"] for event in self.events(room, "message") if event["sender"] == "user"]
                self.assertEqual(said_by_user[-1], said)
                answered = self.events(room, "task_block_answered")[-1]
                self.assertEqual((answered["question"], answered["option"], answered["text"]), (QUESTION, OPTIONS[0], words))

    def test_an_option_the_task_does_not_offer_now_is_refused_and_changes_nothing(self):
        # Catches a click on a card drawn before the partner asked again answering the new question with the old choice.
        for block in ({"cause": "user_decision", "reason": DETAILS, "question": QUESTION, "options": OPTIONS},
                      {"cause": "user_decision", "reason": DETAILS}):
            with self.subTest(options="options" in block):
                room, _ = self.asking(block)
                self.assertCode("task_answer_option_changed", lambda: self.store.answer_task(
                    room, "pick-x", run_id=self.run_id(room), task_id="main", text="", option="Switch later"))
                self.assertEqual(self.task(room, "main")["status"], "blocked")
                self.assertEqual(self.events(room, "task_block_answered"), [])
        room, _ = self.asking({"cause": "user_decision", "reason": DETAILS, "question": QUESTION, "options": OPTIONS})
        # Neither an option nor any words is no answer.
        self.assertCode("invalid_text", lambda: self.store.answer_task(room, "empty", run_id=self.run_id(room),
                                                                       task_id="main", text="  "))

    def test_the_question_put_to_the_user_once_nothing_else_runs_is_the_short_one(self):
        # Catches the goal-level question being the partner's whole background again.
        room, peer = self.asking({"cause": "user_decision", "reason": DETAILS, "question": QUESTION, "options": OPTIONS})
        self.finish(peer, [{"type": "complete", "task_id": "tests", "result": "Concrete checked result."}])
        self.drain(room)
        self.assertEqual(self.task(room, "tests")["status"], "accepted")
        # Nothing else can run: the question goes to the user.
        self.assertTrue(self.store.require_task_decision(room, self.binding(room)))
        objective = self.store.snapshot(room)["objective"]
        self.assertEqual(objective["status"], "needs_user")
        self.assertEqual(objective["next_step"]["question"], "Deliver main：" + QUESTION)


class CheckpointProposalTests(unittest.TestCase):
    def test_a_wrap_up_that_needs_the_user_keeps_its_options_and_one_that_does_not_carries_none(self):
        # Catches the stage question losing its options, an old proposal shape changing its digest, or a bad option
        # refusing the whole assessment.
        base = {"type": "checkpoint", "summary": "Background the user may read.", "next_goal": None,
                "scope_reference": "beanest-objective:x", "question": QUESTION}
        asked = ObjectiveStore.checked_proposal({**base, "decision": "needs_user", "options": [*OPTIONS, {"label": ""}]})
        self.assertEqual((asked["question"], asked["options"]), (QUESTION, OPTIONS))
        for command in ({**base, "decision": "needs_user"}, {**base, "decision": "needs_user", "options": None},
                        {**base, "decision": "needs_user", "options": [OPTIONS[0]]},
                        {**base, "decision": "complete", "question": None, "options": OPTIONS}):
            with self.subTest(command=command):
                self.assertNotIn("options", ObjectiveStore.checked_proposal(command))


def wire(context, commands, *, without=()):
    """A native reply; without names command fields the partner's older schema did not have."""
    reply = native_reply(context, commands)
    for command in reply["commands"]:
        for field in without:
            command.pop(field, None)
    return reply


class DecisionService(pool.PoolService):
    # The pool's own cases run in test_task_pool; here only the cases below.
    locals().update({name: None for name in dir(pool.PoolService) if name.startswith("test_")})

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.block = None
        self.without = ()
        self.asked = 0
        self.resumed_with = None
        self.checkpoint = None

    async def handler(self, agent, context, cwd):
        task = context["task"]
        if context["job"]["job_phase"] == "work" and task["id"] == "T1" and self.block is not None:
            if not self.asked:
                self.asked += 1
                return wire(context, [{"type": "block", "task_id": "T1", "cause": "user_decision", **self.block}],
                            without=self.without)
            self.resumed_with = task.get("help_result")
        if context["job"]["job_phase"] == "checkpoint" and self.checkpoint is not None:
            return wire(context, [{"type": "checkpoint", "decision": "needs_user", "next_goal": None,
                                   "scope_reference": context["objective"]["scope_reference"], **self.checkpoint}],
                        without=self.without)
        return await super().handler(agent, context, cwd)

    async def blocked_while_t2_runs(self):
        release = {"go": False}

        async def until_answered():
            return release["go"]
        self.plan = [pool.plan("T1"), pool.plan("T2")]
        self.holds["T2"] = until_answered          # the other task keeps running while the user decides
        await self.create(["claude", "codex"])
        for _ in range(500):
            if (await self.statuses()).get("T1") == "blocked":
                break
            await asyncio.sleep(0.01)
        state = await self.state()
        self.assertEqual((state["objective"]["status"], (await self.statuses())["T1"]), ("running", "blocked"))
        return state, release

    def t1(self, state):
        return next(task for task in state["team"]["tasks"] if task["id"] == "T1")

    async def test_through_the_job_loop_the_partner_resumes_with_the_option_the_user_chose(self):
        # Catches the options being lost between the partner's reply and the room's state, or the choice
        # never reaching the partner that asked.
        self.block = {"reason": DETAILS, "question": QUESTION, "options": OPTIONS}
        state, release = await self.blocked_while_t2_runs()
        self.assertEqual(self.t1(state)["block_ask"], {"question": QUESTION, "options": OPTIONS})
        self.assertEqual(self.asked, 1, "the reply was taken as it was, not sent back for correction")
        await self.service.answer_task(self.room_id, "pick-1", run_id=state["current_run"]["id"], task_id="T1",
                                       text="", option="Keep the old format")
        release["go"] = True
        await self.settle()
        final = await self.state()
        self.assertEqual(final["objective"]["status"], "complete", final["team"])
        self.assertEqual(self.resumed_with, CHOSEN)
        self.assertEqual({task["id"]: task["status"] for task in final["team"]["tasks"]}, {"T1": "accepted", "T2": "accepted"})

    async def test_a_reply_from_the_older_schema_without_the_new_fields_is_taken_as_it_is(self):
        # Catches a partner whose call was made before the upgrade being sent back to correct a block it wrote right.
        self.block = {"reason": DETAILS}
        self.without = ("question", "options")
        state, release = await self.blocked_while_t2_runs()
        self.assertEqual((self.t1(state)["block_cause"], self.t1(state)["blocked_reason"]), ("user_decision", DETAILS))
        self.assertNotIn("block_ask", self.t1(state))
        self.assertEqual(self.asked, 1)
        await self.service.answer_task(self.room_id, "a-1", run_id=state["current_run"]["id"], task_id="T1", text="Keep it.")
        release["go"] = True
        await self.settle()
        self.assertEqual(self.resumed_with, "The user answered what this task was waiting for, in the app. Their words: Keep it.")

    async def test_options_out_of_shape_in_a_real_reply_are_dropped_without_refusing_it(self):
        # Catches the host being stricter than the partner's own tool: a fifth option, an empty label or a
        # missing field must not cost the reply.
        self.block = {"reason": DETAILS, "question": QUESTION,
                      "options": [*OPTIONS, {"label": "", "effect": "x", "recommended": False}, {"label": "Third"},
                                  {"label": "Fourth", "effect": "y", "recommended": False}, {"label": "Fifth", "effect": "z"}]}
        state, release = await self.blocked_while_t2_runs()
        self.assertEqual(self.asked, 1)
        self.assertEqual([option["label"] for option in self.t1(state)["block_ask"]["options"]],
                         ["Keep the old format", "Switch now", "Third", "Fourth"])
        await self.service.answer_task(self.room_id, "a-1", run_id=state["current_run"]["id"], task_id="T1",
                                       text="", option="Third")
        release["go"] = True
        await self.settle()
        self.assertEqual(self.resumed_with, 'The user answered what this task was waiting for, in the app. '
                                            'They chose your option "Third".')

    async def stage_question(self, without, options):
        self.without = without
        self.checkpoint = {"summary": DETAILS, "question": QUESTION, "options": options}
        self.plan = [pool.plan("T1")]
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "needs_user", state["objective"])
        step = state["objective"]["next_step"]
        self.assertEqual((step["question"], step["summary"]), (QUESTION, DETAILS))
        finished = [event for event in state["events"] if event["kind"] == "objective_checkpoint_finished"]
        return step, finished[-1]

    async def test_a_stage_question_carries_its_options_to_the_room_state(self):
        # Catches the wrap-up's needs_user losing the options on the way to the screen.
        step, finished = await self.stage_question((), OPTIONS)
        self.assertEqual((step["options"], finished["options"]), (OPTIONS, OPTIONS))

    async def test_a_stage_question_in_the_old_shape_still_stops_to_ask(self):
        # Catches a wrap-up written to the older schema being refused for a field it never had.
        step, finished = await self.stage_question(("options",), None)
        self.assertNotIn("options", step)
        self.assertNotIn("options", finished)


class OldSchemaParsing(unittest.TestCase):
    def test_a_native_block_or_checkpoint_without_the_new_fields_parses_as_before(self):
        # Catches the strict native parser asking for fields a call made by an older release never had.
        for phase, command in (("work", {"type": "block", "task_id": "T1", "reason": DETAILS, "cause": "user_decision"}),
                               ("checkpoint", {"type": "checkpoint", "decision": "needs_user", "summary": DETAILS,
                                               "next_goal": None, "scope_reference": "beanest-objective:x", "question": QUESTION})):
            with self.subTest(phase=phase):
                context = {"job": {"job_phase": phase}, "self": "claude", "team": {"plan_author": "codex"},
                           "members": [{"id": "claude"}, {"id": "codex"}], "proposal_base_revision": 0}
                reply = wire(context, [command], without=("question", "options") if phase == "work" else ("options",))
                parsed = _response(json.dumps(reply), "claude", ("claude", "codex"), project=True, team=True, native=True,
                                   native_phase=phase, can_propose=False)
                self.assertEqual({key: value for key, value in parsed["commands"][0].items() if value is not None},
                                 {key: value for key, value in command.items() if value is not None})


class DecisionOverHTTP(long_http.LongTeamResultHTTPTests):
    # The long-result case runs in its own file; here only the case below.
    locals().update({name: None for name in dir(long_http.LongTeamResultHTTPTests) if name.startswith("test_")})

    def setUp(self):
        super().setUp()
        self.answered = threading.Event()
        self.asked = False
        self.resumed_with = None

    async def handler(self, agent, context, cwd):
        phase, task = context["job"]["job_phase"], context.get("task")
        if phase == "work":
            if task["id"] == "D1" and not self.asked:
                self.asked = True
                return native.native_reply(context, [{"type": "block", "task_id": "D1", "cause": "user_decision",
                                                      "reason": DETAILS, "question": QUESTION, "options": OPTIONS}])
            if task["id"] == "D1":
                self.resumed_with = task.get("help_result")
            else:
                deadline = time.monotonic() + scaled(10)
                while not self.answered.is_set():
                    self.assertLess(time.monotonic(), deadline, "D2 was held past the answer")
                    await asyncio.sleep(0.01)
            return native.native_reply(context, [{"type": "complete", "task_id": task["id"], "result": "Done " + task["id"]}])
        if phase in {"plan", "coordinate"}:
            author = not context["team"]["tasks"] and agent == context["team"]["plan_author"]
            return native.native_reply(context, [*([proposal("D1"), proposal("D2")] if author else []), {"type": "plan_ready"}])
        if phase == "review":
            return native.native_reply(context, [{"type": "review", "task_id": task["id"], "verdict": "accept", "reason": "Read it."}])
        return long_http.LongTeamResultHTTPTests.handler(self, agent, context, cwd)

    def test_the_card_reads_the_question_and_options_and_a_chosen_option_reaches_the_partner(self):
        # Catches the whole path the user takes: the room state the window reads, the answer the window posts,
        # and what the partner that asked gets back.
        room = self.create()["room"]["id"]
        deadline = time.monotonic() + scaled(10)
        while True:
            code, state = self.request("GET", "/api/rooms/" + room)
            self.assertEqual(code, 200, state)
            d1 = next((task for task in (state.get("team") or {}).get("tasks", []) if task["id"] == "D1"), None)
            if d1 and d1["status"] == "blocked":
                break
            self.assertLess(time.monotonic(), deadline, state.get("team"))
            time.sleep(0.02)
        self.assertEqual((d1["block_cause"], d1["blocked_reason"]), ("user_decision", DETAILS))
        self.assertEqual(d1["block_ask"], {"question": QUESTION, "options": OPTIONS})
        self.assertEqual(state["objective"]["status"], "running")
        path = "/api/rooms/" + room + "/answer-task"
        run_id = state["current_run"]["id"]
        code, value = self.request("POST", path, {"request_id": str(uuid4()), "run_id": run_id, "task_id": "D1",
                                                  "text": "", "option": "Switch later"})
        self.assertEqual((code, value), (409, {"error": "task_answer_option_changed"}))
        for body, error in (({"text": "  "}, "invalid_text"), ({"text": "", "option": ""}, "invalid_arguments"),
                            ({"text": "", "option": 3}, "invalid_arguments"), ({"option": "Switch now"}, "invalid_arguments")):
            code, value = self.request("POST", path, {"request_id": str(uuid4()), "run_id": run_id, "task_id": "D1", **body})
            self.assertEqual((code, value), (400, {"error": error}), body)
        code, value = self.request("POST", path, {"request_id": str(uuid4()), "run_id": run_id, "task_id": "D1",
                                                  "text": "", "option": "Keep the old format"})
        self.assertEqual(code, 200, value)
        self.answered.set()
        final = self.settled(room)
        self.assertEqual(self.resumed_with, CHOSEN)
        self.assertEqual({task["id"]: task["status"] for task in final["team"]["tasks"]}, {"D1": "accepted", "D2": "accepted"})
        code, status = self.request("GET", "/api/status")
        self.assertIs(status["capabilities"]["task_answer_options_v1"], True)


if __name__ == "__main__":
    unittest.main()
