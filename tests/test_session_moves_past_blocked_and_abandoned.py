"""A partner's session also moves on after a task it put down blocked, and after a call the user gave up on.

Found in a copy of a real room: one partner did seven tasks in a row in the
session an interrupted call had left behind, and its context went from 40,000
to 365,000 tokens. Each task ended blocked (no milestone), and the interrupted
call, though the user's continue had abandoned it, still counted as a doubt
about the session.

Real SQLite, real private trees and the service's own job loop; only the CLI is a
test double (see test_milestone_handoff).
"""
import time
import uuid

from tests import test_milestone_handoff as milestones
from tests import test_native_room_service as native

native_reply = native.native_reply
WAITING_FOR = "The drawing for T1 is not made yet, and only the other tool can make it."


class Independent(milestones.Milestones):
    """Two tasks with no dependency between them, both Claude's."""

    def handler(self, agent, context, cwd):
        phase, board = context["job"]["job_phase"], context["team"]
        if phase in {"plan", "coordinate"} and not board["tasks"] and agent == board["plan_author"]:
            commands = []
            for task_id in self.task_ids:
                commands += [native.proposal(task_id, paths=[f"{task_id}.py"], capability="python", dependencies=[]),
                             {"type": "claim", "task_id": task_id}]
            return native_reply(context, commands + [{"type": "plan_ready"}])
        return self.during(agent, context, cwd) or super().handler(agent, context, cwd)

    def during(self, agent, context, cwd):
        return None

    async def room(self):
        self.service.store.parallel_limits = lambda: {"claude": 3}
        created = await self.create(participants=["claude"])
        await self.settle()
        return await self.service.read_room(created["room"]["id"])


class BlockedTask(Independent):
    there_now = False   # what T1 waited for has arrived

    def during(self, agent, context, cwd):
        task = context.get("task") or {}
        if context["job"]["job_phase"] == "work" and task.get("id") == "T1" and not self.there_now:
            return native_reply(context, [{"type": "block", "task_id": "T1", "reason": WAITING_FOR,
                                           "cause": "external_dependency"}])
        return None

    async def test_a_task_put_down_blocked_sends_the_next_task_to_a_new_session_that_is_told_what_it_waits_for(self):
        # Catches the next task resuming the session that blocked T1 (so a partner whose tasks all end blocked
        # carries every one of them in one session), and the record the host writes leaving out why T1 waits.
        state = await self.room()
        blocked_in = self.made_by("claude", "work", "T1")[0]
        work_t2 = self.calls("claude", "work", "T2")[0]
        self.assertIsNone(work_t2["session_id"], "T2 must start a new session, not resume the one that blocked T1")
        milestone = [event for event in self.events(state, "session_milestone", "claude") if event["task_id"] == "T1"]
        self.assertEqual([(event["phase"], event["record_seq"]) for event in milestone[:1]], [("work", None)])
        rotated = self.events(state, "partner_session_rotated", "claude")
        self.assertEqual([(event["scope"], event["previous_session_id"], event.get("written_by")) for event in rotated[:1]],
                         [("task", blocked_in, "host")])
        done = work_t2["context"]["round_handoff"]["done"]
        self.assertEqual(len(done), 1)
        self.assertIn('T1 "', done[0])
        self.assertIn("(blocked): " + WAITING_FOR, done[0])

    async def test_coming_back_to_a_task_put_down_blocked_after_another_task_starts_a_new_session(self):
        # Catches a partner's every return to a waiting task resuming whichever session it has: the task was
        # touched earlier in the round, so the session that had since done T2 was kept for it, and a partner
        # with several waiting tasks went round them all in one session.
        state = await self.room()
        did_t2 = self.made_by("claude", "work", "T2")[0]
        self.there_now = True
        await self.service.send_message(state["room"]["id"], "The drawing is there now.", "all", str(uuid.uuid4()),
                                        intent="continue", binding=state["continuation"]["binding"])
        await self.settle()
        again = self.calls("claude", "work", "T1")
        self.assertEqual(len(again), 2, "T1 is looked at once more")
        self.assertIsNone(again[1]["session_id"], "coming back to T1 must not resume the session that did T2")
        self.assertNotEqual(self.made_by("claude", "work", "T1")[1], did_t2)
        self.assertEqual(again[1]["context"]["round_handoff"]["done"][-1][:4], 'T2 "')


class BlockedThenLookedAtAgainAtOnce(Independent):
    blocked = 0

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.task_ids = ["T1"]

    def during(self, agent, context, cwd):
        task = context.get("task") or {}
        if context["job"]["job_phase"] == "work" and task.get("id") == "T1" and not self.blocked:
            self.blocked += 1
            return native_reply(context, [{"type": "block", "task_id": "T1", "reason": "The check tool crashed.",
                                           "cause": "technical"}])
        return None

    async def test_a_task_looked_at_again_straight_after_it_blocked_stays_in_the_session_that_blocked_it(self):
        # Catches the move going too far: the host sends a technically blocked task back at once, and the
        # session that just looked into the failure is the one that knows what it tried.
        await self.room()
        made = self.made_by("claude", "work", "T1")
        self.assertEqual(len(made), 2, "the host sends the blocked task back once")
        self.assertEqual(self.calls("claude", "work", "T1")[1]["session_id"], made[0])


class EarlierUnknownCall(Independent):
    """While T1's call runs, the session is given an earlier call of unknown outcome whose cleanup is confirmed."""

    abandon = None
    planted = None
    held = None     # the task of this partner's that the planted call was working on, if any
    outcome = "unknown"
    cleanup = True
    blocked_it = False  # the planted call ended by blocking the task it worked on

    def during(self, agent, context, cwd):
        task = context.get("task") or {}
        if context["job"]["job_phase"] == "work" and task.get("id") == "T1" and self.planted is None:
            store, planted = self.service.store, str(uuid.uuid4())
            with store._connection(write=True) as db:
                room_id, session = db.execute("SELECT room_id,session_id FROM members WHERE provider='claude'").fetchone()
                db.execute("INSERT INTO jobs(id,room_id,provider,kind,status,text,error,created_at) VALUES(?,?,?,?,?,?,?,?)",
                           (planted, room_id, "claude", "team_work", self.outcome, "interrupted",
                            "invoke_interrupted" if self.outcome == "unknown" else None, time.time()))
                if self.held:
                    run_id = db.execute("SELECT current_run_id FROM teams WHERE room_id=?", (room_id,)).fetchone()[0]
                    db.execute("INSERT INTO team_jobs(job_id,room_id,run_id,phase,task_id,plan_revision) VALUES(?,?,?,?,?,0)",
                               (planted, room_id, run_id, "work", self.held))
                store._event(db, room_id, "job_claimed", sender="claude", job_id=planted, session_id=session)
                store._event(db, room_id, "job_cleanup", sender="system", job_id=planted, provider="claude",
                             cleanup_confirmed=self.cleanup)
                if self.blocked_it:
                    store._event(db, room_id, "task_blocked", sender="claude", job_id=planted, task_id=self.held,
                                 cause="external_dependency", reason="Waits for a drawing.")
                if self.abandon:
                    store._event(db, room_id, "native_unconfirmed_calls_abandoned", sender="user", job_ids=[planted],
                                 errors=["invoke_interrupted"], unverified_job_ids=[], old_calls_replayed=False,
                                 old_commands_accepted=False)
            self.planted = planted
        return None


class AbandonedCall(EarlierUnknownCall):
    abandon = True

    async def test_a_call_the_user_gave_up_on_no_longer_keeps_the_session_for_every_later_task(self):
        # Catches an interrupted call that the user's continue abandoned still counting as a doubt about the
        # session: every later task then resumed that one session.
        await self.room()
        self.assertIsNotNone(self.planted, "the call of unknown outcome must have been planted during T1")
        self.assertIsNone(self.calls("claude", "work", "T2")[0]["session_id"])


class AbandonedCallWithUnconfirmedCleanup(EarlierUnknownCall):
    abandon = True
    cleanup = False

    async def test_an_abandoned_calls_old_cleanup_receipt_does_not_block_later_quota_retirement(self):
        state = await self.room()
        with self.service.store._connection() as db:
            self.assertTrue(self.service.store._team.provider_clean(db, state["room"]["id"], "claude"))


class UnsettledCallWithUnconfirmedCleanup(EarlierUnknownCall):
    cleanup = False

    async def test_an_unconfirmed_call_that_was_not_abandoned_still_blocks_quota_retirement(self):
        state = await self.room()
        with self.service.store._connection() as db:
            self.assertFalse(self.service.store._team.provider_clean(db, state["room"]["id"], "claude"))


class AbandonedCallOnATaskStillHeld(EarlierUnknownCall):
    abandon = True
    held = "T3"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.task_ids = ["T1", "T2", "T3"]

    async def test_a_task_whose_only_unfinished_call_was_given_up_on_does_not_keep_the_session_either(self):
        # Catches the interrupted task itself keeping the session: it stays this partner's, assigned and
        # unfinished, so until it was done every other task resumed the session that was interrupted on it
        # (in the real room that was seven tasks). Its abandoned call is not work the session still holds.
        state = await self.room()
        self.assertIsNotNone(self.planted)
        self.assertIsNone(self.calls("claude", "work", "T2")[0]["session_id"])
        self.assertEqual(next((task["status"], task["review_kind"]) for task in state["team"]["tasks"] if task["id"] == "T3"),
                         ("accepted", "clone_review"))


class EarlierCallOnATaskStillHeld(EarlierUnknownCall):
    """The session's earlier call on T3 finished without finishing T3, which is still this partner's to do."""

    outcome = "completed"
    held = "T3"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.task_ids = ["T1", "T2", "T3"]

    async def test_a_task_the_session_still_has_in_hand_keeps_the_session(self):
        # Catches the fix going too far: work the session left unfinished without putting it down has no
        # record, so the session goes on. It also shows the planted call is what the test below turns on.
        await self.room()
        self.assertIsNotNone(self.planted)
        self.assertEqual(self.calls("claude", "work", "T2")[0]["session_id"], self.made_by("claude", "work", "T1")[0])


class EarlierCallThatBlockedATaskOpenedAgain(EarlierCallOnATaskStillHeld):
    blocked_it = True
    test_a_task_the_session_still_has_in_hand_keeps_the_session = None

    async def test_a_task_the_session_put_down_blocked_and_that_was_opened_again_does_not_keep_the_session(self):
        # Catches a session from before this rule, which had blocked several tasks, being kept by every one of
        # them once they were opened again: in the real room its first seven calls after a restart resumed it.
        await self.room()
        self.assertIsNotNone(self.planted)
        self.assertIsNone(self.calls("claude", "work", "T2")[0]["session_id"])


class UnsettledCall(EarlierUnknownCall):
    abandon = False

    async def test_a_call_of_unknown_outcome_that_nobody_gave_up_on_still_keeps_the_session(self):
        # Catches the fix going too far: a call whose outcome is unknown and unsettled is a doubt only the
        # session that made it can clear up, so the session stays. It also shows the planted call is what
        # the test above turns on.
        await self.room()
        self.assertIsNotNone(self.planted)
        self.assertEqual(self.calls("claude", "work", "T2")[0]["session_id"], self.made_by("claude", "work", "T1")[0])
