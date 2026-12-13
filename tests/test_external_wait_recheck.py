"""A task waiting for something outside the room is rechecked by its owner, not replanned on every retry.

Real SQLite task boards and the real native room service; provider transport is fake.
"""
import unittest
from unittest.mock import patch

from local_agent_coordinator import room_service, team_store
from tests import test_native_room_service as native


class ExternalWaitTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = native.NativeRoomServiceTests.asyncSetUp
    asyncTearDown = native.NativeRoomServiceTests.asyncTearDown
    handler = native.NativeRoomServiceTests.handler
    create = native.NativeRoomServiceTests.create
    settle = native.NativeRoomServiceTests.settle

    def waiting_handler(self, state):
        """T1's owner blocks on an outside condition until state["free"]; planners never add anything."""
        original = self.handler

        def handler(agent, context, cwd):
            phase, task = context["job"]["job_phase"], context["task"]
            state["calls"].append((phase, agent))
            if phase == "work" and task["id"] == "T1" and not state["free"]:
                state["checks"] += 1
                return native.native_reply(context, [{"type": "block", "task_id": "T1", "cause": "external_dependency",
                    "reason": f"Check {state['checks']}: another room still holds the exclusive lease."}])
            return original(agent, context, cwd)
        return handler

    async def retry(self, room, rounds=1, *, recheck_after=(0,)):
        """Let the host's automatic continue fire `rounds` times, with no waiting.

        recheck_after: how long a task waiting outside the room is left alone after each look.
        """
        with patch.object(room_service, "_AUTO_CONTINUE_DELAY_SECONDS", 0), \
                patch.object(room_service, "_AUTO_CONTINUE_BACKOFF_SECONDS", (0,)), \
                patch.object(team_store, "_OUTSIDE_RECHECK_SECONDS", recheck_after):
            for _ in range(rounds):
                before = len([e for e in (await self.service.read_room(room))["events"] if e["kind"] == "objective_auto_continued"])
                for _ in range(20):
                    await self.service.expire_tasks()
                    state = self.service._auto_continues.get(room)
                    if state and state["task"] is not None:
                        await state["task"]
                    await self.settle()
                    now = await self.service.read_room(room)
                    if len([e for e in now["events"] if e["kind"] == "objective_auto_continued"]) > before:
                        break

    def events(self, snapshot, kind):
        return [event for event in snapshot["events"] if event["kind"] == kind]

    async def start(self, **state):
        state = {"free": False, "checks": 0, "calls": [], **state}
        self.fake.handler = self.waiting_handler(state)
        room = (await self.create())["room"]["id"]
        await self.settle()
        return room, state

    async def test_the_owner_alone_looks_again_on_each_retry_and_finishes_once_the_condition_holds(self):
        # Catches the 2026-12-12 art room: three tasks waited for another room's exclusive lease; every
        # hourly retry asked the planners for prerequisites (one of them failing each time), they
        # confirmed the plan, and the run stopped as "no executable plan". The owners were never asked
        # to look again, so the room could not resume even after the lease was free.
        room, state = await self.start()
        first = await self.service.read_room(room)
        # The team gets its one chance to plan around the block: one other partner is asked about it
        # (nobody confirms a plan, and the board does not go back to planning). It can add nothing,
        # and the stop says why. (Calls of one step run side by side, so their order within the step
        # is not fixed.)
        self.assertEqual(sorted(state["calls"][:2]), [("plan", "claude"), ("plan", "codex")])
        self.assertEqual(state["calls"][2:], [("work", "claude"), ("user", "codex")])
        self.assertEqual((first["objective"]["status"], first["objective"]["stop_reason"], first["stop_kind"]),
                         ("stopped", "external_dependency_waiting", "auto"))
        for check in (2, 3):
            state["calls"].clear()
            await self.retry(room)
            waiting = await self.service.read_room(room)
            self.assertEqual(state["calls"], [("work", "claude")])
            self.assertEqual((waiting["objective"]["status"], waiting["objective"]["stop_reason"], waiting["stop_kind"]),
                             ("stopped", "external_dependency_waiting", "auto"))
            task = waiting["team"]["tasks"][0]
            self.assertEqual((task["status"], task["block_cause"], task["blocked_reason"]),
                             ("blocked", "external_dependency", f"Check {check}: another room still holds the exclusive lease."))
        self.assertEqual(len(self.events(waiting, "blocked_tasks_offered")), 1)
        self.assertEqual(self.events(waiting, "objective_decision_required"), [])
        self.assertEqual([event["task_ids"] for event in self.events(waiting, "outside_wait_rechecked")], [["T1"], ["T1"]])
        # Every stop names the task waiting outside, the first one (after the partner's look) included.
        self.assertEqual([event["task_ids"] for event in self.events(waiting, "outside_wait_started")], [["T1"], ["T1"], ["T1"]])
        state["calls"].clear()
        state["free"] = True
        await self.retry(room)
        done = await self.service.read_room(room)
        self.assertEqual(state["calls"], [("work", "claude"), ("review", "codex"), ("checkpoint", "claude"),
                                          ("checkpoint_review", "codex")])
        self.assertEqual((done["objective"]["status"], done["team"]["tasks"][0]["status"]), ("complete", "accepted"))

    async def test_the_owner_is_told_to_check_the_condition_first_and_given_its_earlier_report(self):
        # Catches: the task coming back to its owner as plain work, with the report of what it
        # was waiting for wiped, so the owner starts over instead of looking at the condition.
        room, state = await self.start()
        seen = []
        waiting = self.fake.handler

        def handler(agent, context, cwd):
            if context["job"]["job_phase"] == "work":
                seen.append(context["task"]["help_result"])
            return waiting(agent, context, cwd)
        self.fake.handler = handler
        await self.retry(room)
        self.assertEqual(seen, [
            "Host: this task was waiting for a condition outside this room. Before anything else, check whether "
            "that condition holds now. If it does, carry on with the task. If it does not, block again with cause "
            "external_dependency and say only what is still missing; do not repeat work already done. "
            "Your earlier report: Check 1: another room still holds the exclusive lease."])

    async def test_a_reworded_report_of_the_same_wait_does_not_reset_the_growing_pause(self):
        # Catches: the pause before the next look falling back to seconds because the owner
        # words its report differently each time; a long wait would then be checked every minute.
        room, state = await self.start()
        self.assertEqual(self.service.store.auto_continue_state(room)[1], 0)
        await self.retry(room)
        self.assertEqual(self.service.store.auto_continue_state(room)[1], 1)
        await self.retry(room)
        self.assertEqual(state["checks"], 3)
        self.assertEqual(self.service.store.auto_continue_state(room)[1], 2)

    async def test_a_room_that_stopped_the_old_way_has_its_owner_look_on_the_next_retry(self):
        # Catches: rooms already stopped as team_plan_stalled before this change (the art room
        # itself) going through one more planning round before any owner looks.
        room, state = await self.start()
        with self.service.store._connection(write=True) as db:
            db.execute("UPDATE teams SET stop_reason='team_plan_stalled' WHERE room_id=?", (room,))
            db.execute("UPDATE objectives SET stop_reason='team_plan_stalled' WHERE room_id=?", (room,))
        state["calls"].clear()
        state["free"] = True
        await self.retry(room)
        self.assertEqual(state["calls"][0], ("work", "claude"))
        self.assertEqual((await self.service.read_room(room))["objective"]["status"], "complete")

    async def test_a_question_for_the_user_stays_on_its_task_while_the_other_wait_is_rechecked(self):
        # Catches: the outside wait being put to the user as a question, or the user's own
        # question being cleared or asked again on every look.
        original = self.handler
        calls = []

        def handler(agent, context, cwd):
            phase, task, board = context["job"]["job_phase"], context["task"], context["team"]
            calls.append((phase, task["id"] if task else None))
            if phase in {"plan", "coordinate"} and not board["tasks"] and agent == board["plan_author"]:
                return native.native_reply(context, [
                    native.proposal("T1", paths=["main.py", "notes.md"], capability="python"),
                    native.proposal("T2", paths=["choice.md"], capability="python"), {"type": "plan_ready"}])
            if phase == "work" and task["id"] == "T1":
                return native.native_reply(context, [{"type": "block", "task_id": "T1", "cause": "external_dependency",
                                                      "reason": "Another room still holds the exclusive lease."}])
            if phase == "work" and task["id"] == "T2":
                return native.native_reply(context, [{"type": "block", "task_id": "T2", "cause": "user_decision",
                                                      "reason": "Pick A or B."}])
            return original(agent, context, cwd)
        self.fake.handler = handler
        room = (await self.create())["room"]["id"]
        await self.settle()
        before = await self.service.read_room(room)
        self.assertEqual(before["objective"]["stop_reason"], "external_dependency_waiting", before["team"])
        asked = len(self.events(before, "objective_decision_required"))
        calls.clear()
        await self.retry(room)
        after = await self.service.read_room(room)
        self.assertEqual(calls, [("work", "T1")])
        self.assertEqual((after["objective"]["status"], after["objective"]["stop_reason"]),
                         ("stopped", "external_dependency_waiting"))
        self.assertEqual({task["id"]: (task["status"], task["block_cause"], task["blocked_reason"]) for task in after["team"]["tasks"]},
                         {"T1": ("blocked", "external_dependency", "Another room still holds the exclusive lease."),
                          "T2": ("blocked", "user_decision", "Pick A or B.")})
        self.assertEqual(len(self.events(after, "objective_decision_required")), asked)

    async def test_work_that_waits_behind_the_outside_condition_runs_once_it_holds(self):
        # Catches: a task that only depended on the waiting one being frozen by the stop and
        # never handed out again, so the room stayed unfinished after the condition held.
        original = self.handler
        state = {"free": False, "calls": []}

        def handler(agent, context, cwd):
            phase, task, board = context["job"]["job_phase"], context["task"], context["team"]
            if phase in {"work", "review"}:
                state["calls"].append((phase, task["id"]))
            if phase in {"plan", "coordinate"} and not board["tasks"] and agent == board["plan_author"]:
                return native.native_reply(context, [
                    native.proposal("T1", paths=["main.py", "notes.md"], capability="python"),
                    native.proposal("T2", paths=["after.md"], capability="python", dependencies=["T1"]), {"type": "plan_ready"}])
            if phase == "work" and task["id"] == "T1" and not state["free"]:
                return native.native_reply(context, [{"type": "block", "task_id": "T1", "cause": "external_dependency",
                                                      "reason": "Another room still holds the exclusive lease."}])
            if phase == "work" and task["id"] == "T2":
                return native.native_reply(context, [{"type": "complete", "task_id": "T2", "result": "Did the step that came after."}])
            if phase == "review" and task["id"] == "T2":
                return native.native_reply(context, [{"type": "review", "task_id": "T2", "verdict": "accept", "reason": "Read it."}])
            return original(agent, context, cwd)
        self.fake.handler = handler
        room = (await self.create())["room"]["id"]
        await self.settle()
        stopped = await self.service.read_room(room)
        self.assertEqual({task["id"]: (task["status"], task["block_cause"], task["blocked_reason"]) for task in stopped["team"]["tasks"]},
                         {"T1": ("blocked", "external_dependency", "Another room still holds the exclusive lease."),
                          "T2": ("blocked", None, "external_dependency_waiting")})
        state["calls"].clear()
        await self.retry(room)
        self.assertEqual(state["calls"], [("work", "T1")])
        state["calls"].clear()
        state["free"] = True
        await self.retry(room)
        done = await self.service.read_room(room)
        self.assertEqual(sorted(state["calls"]), [("review", "T1"), ("review", "T2"), ("work", "T1"), ("work", "T2")])
        self.assertEqual((done["objective"]["status"], {task["id"]: task["status"] for task in done["team"]["tasks"]}),
                         ("complete", {"T1": "accepted", "T2": "accepted"}))

    async def test_the_hosts_limit_on_tries_does_not_count_the_looks_at_an_outside_wait(self):
        # Catches the host's six automatic tries on one task (stop_policy.TASK_AUTO_ATTEMPTS) counting the
        # owner's scheduled looks at an outside wait, or the continues that bring them about, so that a long
        # wait was given up after six looks and the work behind it never ran once the condition held.
        original = self.handler
        state = {"free": False, "calls": []}

        def handler(agent, context, cwd):
            phase, task, board = context["job"]["job_phase"], context["task"], context["team"]
            if phase in {"work", "review"}:
                state["calls"].append((phase, task["id"]))
            if phase in {"plan", "coordinate"} and not board["tasks"] and agent == board["plan_author"]:
                return native.native_reply(context, [
                    native.proposal("T1", paths=["main.py", "notes.md"], capability="python"),
                    native.proposal("T2", paths=["after.md"], capability="python", dependencies=["T1"]), {"type": "plan_ready"}])
            if phase == "work" and task["id"] == "T1" and not state["free"]:
                return native.native_reply(context, [{"type": "block", "task_id": "T1", "cause": "external_dependency",
                                                      "reason": "Another room still holds the exclusive lease."}])
            if phase == "work" and task["id"] == "T2":
                return native.native_reply(context, [{"type": "complete", "task_id": "T2", "result": "Did the step that came after."}])
            if phase == "review" and task["id"] == "T2":
                return native.native_reply(context, [{"type": "review", "task_id": "T2", "verdict": "accept", "reason": "Read it."}])
            return original(agent, context, cwd)
        self.fake.handler = handler
        room = (await self.create())["room"]["id"]
        await self.settle()
        await self.retry(room, rounds=8)
        waiting = await self.service.read_room(room)
        self.assertEqual(state["calls"], [("work", "T1")] * 9)
        self.assertEqual((waiting["objective"]["status"], waiting["objective"]["stop_reason"], waiting["stop_kind"]),
                         ("stopped", "external_dependency_waiting", "auto"))
        self.assertIsNone(waiting["auto_recovery"])
        self.assertEqual([event for event in waiting["events"] if event["kind"] == "auto_attempt"], [])
        state["calls"].clear()
        state["free"] = True
        await self.retry(room)
        done = await self.service.read_room(room)
        self.assertEqual(sorted(state["calls"]), [("review", "T1"), ("review", "T2"), ("work", "T1"), ("work", "T2")])
        self.assertEqual((done["objective"]["status"], {task["id"]: task["status"] for task in done["team"]["tasks"]}),
                         ("complete", {"T1": "accepted", "T2": "accepted"}))

    async def test_a_retry_that_comes_before_the_tasks_own_interval_leaves_it_alone(self):
        # Catches the night of 2026-12-12: the art room also had a task stalled for another reason,
        # so the host retried every few minutes, and every retry sent all three waiting tasks back to
        # their owners. Thirty-six full work calls that only said "still not there" used a quarter of
        # the week's Codex quota. A task now waits out its own growing interval, whatever the room does.
        room, state = await self.start()
        await self.retry(room, recheck_after=(300, 900))  # never looked before: looks at once
        self.assertEqual(state["checks"], 2)
        state["calls"].clear()
        await self.retry(room, rounds=3, recheck_after=(300, 900))
        waiting = await self.service.read_room(room)
        self.assertEqual(state["calls"], [])
        self.assertEqual(state["checks"], 2)
        task = waiting["team"]["tasks"][0]
        self.assertEqual((task["status"], task["block_cause"], task["blocked_reason"]),
                         ("blocked", "external_dependency", "Check 2: another room still holds the exclusive lease."))
        self.assertEqual((waiting["objective"]["status"], waiting["objective"]["stop_reason"], waiting["stop_kind"]),
                         ("stopped", "external_dependency_waiting", "auto"))
        self.assertEqual(len(self.events(waiting, "blocked_tasks_offered")), 1)
        # The interval is the task's own: another task nobody has looked at yet is due at once.
        with patch.object(team_store, "_OUTSIDE_RECHECK_SECONDS", (300, 900)), self.service.store._connection() as db:
            team = self.service.store._team
            self.assertEqual((team._outside_recheck_due(db, room, "T1"), team._outside_recheck_due(db, room, "T9")), (False, True))
        # Its interval over, it is looked at again.
        with self.service.store._connection(write=True) as db:
            db.execute("UPDATE events SET value_json=json_set(value_json,'$.created_at',json_extract(value_json,'$.created_at')-301) "
                       "WHERE room_id=? AND json_extract(value_json,'$.kind')='outside_wait_rechecked'", (room,))
        await self.retry(room, recheck_after=(300, 900))
        self.assertEqual(state["checks"], 3)
        # The second interval is the longer one.
        with self.service.store._connection(write=True) as db:
            db.execute("UPDATE events SET value_json=json_set(value_json,'$.created_at',json_extract(value_json,'$.created_at')-301) "
                       "WHERE room_id=? AND json_extract(value_json,'$.kind')='outside_wait_rechecked'", (room,))
        await self.retry(room, recheck_after=(300, 900))
        self.assertEqual(state["checks"], 3)
        with self.service.store._connection(write=True) as db:
            db.execute("UPDATE events SET value_json=json_set(value_json,'$.created_at',json_extract(value_json,'$.created_at')-600) "
                       "WHERE room_id=? AND json_extract(value_json,'$.kind')='outside_wait_rechecked'", (room,))
        await self.retry(room, recheck_after=(300, 900))
        self.assertEqual(state["checks"], 4)

    async def host_continues(self, room, rounds):
        """The host's own continue, `rounds` times, with no pauses at all (also within one run)."""
        with patch.object(room_service, "_AUTO_CONTINUE_RETRY_SECONDS", 0), \
                patch.object(room_service, "_auto_continue_delay", lambda attempts: 0):
            await self.retry(room, rounds)

    async def test_a_task_the_host_gave_up_on_is_not_handed_to_the_team_again_by_later_rounds(self):
        # Catches a task whose automatic tries were all spent (stop_policy.TASK_AUTO_ATTEMPTS) being marked
        # for the team again by every new round the host opens, here the rounds that recheck another task's
        # outside wait: a partner was asked about it once more in each, although it waits for the user.
        original = self.handler
        calls = []

        def handler(agent, context, cwd):
            phase, task, board = context["job"]["job_phase"], context["task"], context["team"]
            calls.append((phase, task["id"] if task else None))
            if phase in {"plan", "coordinate"} and not board["tasks"] and agent == board["plan_author"]:
                return native.native_reply(context, [
                    native.proposal("T1", paths=["main.py", "notes.md"], capability="python"),
                    native.proposal("T2", paths=["layout.md"], capability="python"), {"type": "plan_ready"}])
            if phase == "work" and task["id"] == "T1":
                return native.native_reply(context, [{"type": "block", "task_id": "T1", "cause": "external_dependency",
                                                      "reason": "Another room still holds the exclusive lease."}])
            if phase == "work" and task["id"] == "T2":
                return native.native_reply(context, [{"type": "block", "task_id": "T2", "cause": "coordination_required",
                                                      "reason": "The layout needs another partner's split first."}])
            return original(agent, context, cwd)
        self.fake.handler = handler
        room = (await self.create())["room"]["id"]
        await self.settle()

        def tries(snapshot):
            return [event for event in self.events(snapshot, "auto_attempt") if event["scope"] == "task:T2"]
        for _ in range(12):
            spent = await self.service.read_room(room)
            if len(tries(spent)) >= 6 and spent["objective"]["stop_reason"] == "external_dependency_waiting":
                break
            await self.host_continues(room, 1)
        self.assertEqual([event["action"] for event in tries(spent)], ["replan"] * 6)
        self.assertEqual(spent["objective"]["stop_reason"], "external_dependency_waiting")
        offers, run = len(self.events(spent, "blocked_tasks_offered")), spent["current_run"]["number"]
        calls.clear()
        await self.host_continues(room, 4)
        later = await self.service.read_room(room)
        self.assertGreaterEqual(later["current_run"]["number"], run + 2, "the host opened new rounds")
        self.assertEqual(sorted(set(calls)), [("work", "T1")], "only T1's owner looked; nobody was asked about T2")
        self.assertEqual(len(self.events(later, "blocked_tasks_offered")), offers)
        self.assertEqual(len(tries(later)), 6)
        t2 = next(task for task in later["team"]["tasks"] if task["id"] == "T2")
        self.assertEqual((t2["status"], t2["block_cause"]), ("blocked", "coordination_required"))
        # Pressing continue is the user's one more try: a partner is asked about T2 again.
        calls.clear()
        current = later["current_run"]
        await self.service.objective_action(room, "restart-objective", "user-continue-1", run_id=current["id"],
                                            revision=current["revision"], digest=current["digest"],
                                            execution_policy={"mode": "autonomous"})
        await self.settle()
        pressed = await self.service.read_room(room)
        self.assertEqual(len(self.events(pressed, "blocked_tasks_offered")), offers + 1)
        self.assertIn(("user", None), calls)

    async def test_a_failed_look_by_the_team_is_not_put_to_the_user_as_a_question(self):
        # Catches the one call that asks a partner about an outside wait failing without stopping the room
        # (here its reply is refused twice, so no correction is left): the task kept its "ask the team" mark,
        # nothing else could run, and the host put the wait to the user as a question before it settled.
        state = {"free": False, "checks": 0, "calls": [], "refused": 0}
        waiting = self.waiting_handler(state)

        def handler(agent, context, cwd):
            if context["job"]["job_phase"] == "user":
                state["refused"] += 1
                reply = native.native_reply(context, [])
                reply["commands"] = [{"type": "propose", "id": "X1"}]  # not a whole command: refused
                return reply
            return waiting(agent, context, cwd)
        self.fake.handler = handler
        room = (await self.create())["room"]["id"]
        await self.settle()
        first = await self.service.read_room(room)
        self.assertEqual(state["refused"], 2, "the reply and its correction were both refused")
        self.assertEqual(len(self.events(first, "native_response_blocked")), 1)
        self.assertEqual(self.events(first, "objective_decision_required"), [])
        self.assertEqual((first["objective"]["status"], first["objective"]["stop_reason"], first["stop_kind"]),
                         ("stopped", "external_dependency_waiting", "auto"))
        task = first["team"]["tasks"][0]
        self.assertEqual((task["status"], task["block_cause"]), ("blocked", "external_dependency"))
        # The owner looks again on the task's own interval, as after a look that went through.
        state["calls"].clear()
        state["free"] = True
        await self.retry(room)
        done = await self.service.read_room(room)
        self.assertEqual(state["calls"][0], ("work", "claude"))
        self.assertEqual(done["objective"]["status"], "complete")
        self.assertEqual(self.events(done, "objective_decision_required"), [])

if __name__ == "__main__":
    unittest.main()
