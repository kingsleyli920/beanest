"""A task that asks the user first gets what the user already said to its owner while that call ran.

The real case: the user answered a question in the composer while the partner's long call was
still running; the call ended without rereading its inbox and asked the same question, and the
room stopped to ask the user again. Fictional project, real SQLite and the real job loop; only the
native transport is synthetic (see test_task_pool).
"""
import asyncio
import unittest

from test_native_room_service import native_reply
import test_task_pool as pool

ASK = "Replacing the old dash frees movement 0.38 seconds earlier. Do you allow that change?"
SAID = "Yes, fix the dash recovery; keep the distance and the cooldown."


class WordsSaidDuringTheCall(pool.PoolService):
    # The pool's own cases run in test_task_pool; here only the cases below.
    locals().update({name: None for name in dir(pool.PoolService) if name.startswith("test_")})

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.spoken = asyncio.Event()
        self.blocks_left = 1
        self.resumed_with = []

    async def until_spoken(self):
        return self.spoken.is_set()

    async def handler(self, agent, context, cwd):
        task = context["task"]
        if context["job"]["job_phase"] == "work" and task["id"] == "T1":
            self.works.append((context["self"], "T1"))
            if self.works.count((context["self"], "T1")) > 1:
                self.resumed_with.append(task.get("help_result"))
            else:
                for _ in range(500):
                    if self.spoken.is_set():
                        break
                    await asyncio.sleep(0.01)
            if self.blocks_left:
                self.blocks_left -= 1
                return native_reply(context, [{"type": "block", "task_id": "T1", "cause": "user_decision", "reason": ASK}])
            for path in task["write_paths"]:
                (cwd / path).write_text("# T1\n")
            return native_reply(context, [{"type": "complete", "task_id": "T1", "result": "Written."}])
        return await super().handler(agent, context, cwd)

    async def owner_of_running_t1(self):
        for _ in range(500):
            for member, task_id in self.works:
                if task_id == "T1":
                    return member
            await asyncio.sleep(0.01)
        self.fail("T1 never started")

    async def speak_while_t1_runs(self, target):
        owner = await self.owner_of_running_t1()
        await self.service.send_message(self.room_id, SAID, target(owner), "said-mid-call", source="user")
        self.spoken.set()
        return owner

    def events(self, kind):
        return [event for event in self.service.store.snapshot(self.room_id)["events"] if event["kind"] == kind]

    async def test_the_owner_goes_on_with_the_words_and_the_room_never_asks(self):
        # Catches the real gap: the room stopped with "needs you" for a question the user had just answered.
        self.plan = [pool.plan("T1")]
        await self.create(["claude", "codex"])
        await self.speak_while_t1_runs(lambda owner: "all")
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assertEqual(len(self.resumed_with), 1)
        self.assertIn("You asked the user: " + ASK, self.resumed_with[0])
        self.assertTrue(self.resumed_with[0].endswith("Their words: " + SAID), self.resumed_with[0])
        self.assertEqual(self.events("objective_decision_required"), [])
        answered = self.events("task_block_answered")
        self.assertEqual([(event["task_id"], event["question"], event["text"], event.get("said_during_call")) for event in answered],
                         [("T1", ASK, SAID, True)])
        # The user's words stay said once: handing them on is not another message from the user.
        self.assertEqual([event["text"] for event in self.events("message") if event["sender"] == "user"].count(SAID), 1)

    async def test_words_to_the_owner_alone_count_too(self):
        # Catches matching only messages to everyone, when the user addressed the partner that asked.
        self.plan = [pool.plan("T1")]
        await self.create(["claude", "codex"])
        await self.speak_while_t1_runs(lambda owner: owner)
        await self.settle()
        self.assertEqual((await self.state())["objective"]["status"], "complete")
        self.assertEqual(len(self.resumed_with), 1)

    async def test_if_the_words_do_not_settle_it_the_second_block_goes_to_the_user(self):
        # Catches a loop: handing the same words back every time the owner asks again.
        self.plan = [pool.plan("T1")]
        self.blocks_left = 2
        await self.create(["claude", "codex"])
        await self.speak_while_t1_runs(lambda owner: "all")
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "needs_user", state["team"])
        self.assertEqual(len(self.resumed_with), 1)
        self.assertEqual(len(self.events("objective_decision_required")), 1)
        self.assertEqual(len(self.events("task_block_answered")), 1)
        self.assertIn(ASK, state["objective"]["next_step"]["question"])

    async def test_words_to_the_other_partner_are_not_handed_on(self):
        # Catches words meant for someone else being taken as this task's answer.
        self.plan = [pool.plan("T1")]
        await self.create(["claude", "codex"])
        await self.speak_while_t1_runs(lambda owner: "codex" if owner == "claude" else "claude")
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "needs_user", state["team"])
        self.assertEqual(self.resumed_with, [])
        self.assertEqual(self.events("task_block_answered"), [])

    async def test_without_words_during_the_call_the_question_goes_straight_to_the_user(self):
        # Catches the handover firing on its own, which would cost a call before every real question.
        self.plan = [pool.plan("T1")]
        self.spoken.set()
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "needs_user", state["team"])
        self.assertEqual(self.resumed_with, [])
        self.assertEqual(len(self.events("objective_decision_required")), 1)


if __name__ == "__main__":
    unittest.main()
