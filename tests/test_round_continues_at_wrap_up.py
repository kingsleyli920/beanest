"""At wrap-up a partner says whether the goal is met; if not, it adds tasks and the same round goes on.

Only a goal said to be met gets one completion check. Real SQLite task boards, private trees and
the real native room service; provider transport is fake.
"""
import unittest

from tests import test_native_room_service as native


def proposal(task_id, path, dependencies=()):
    return {"type": "propose", "id": task_id, "title": "Task " + task_id, "description": "Change " + path + ".",
            "acceptance": path + " is changed.", "dependencies": list(dependencies), "write_paths": [path],
            "capability": "python"}


class RoundContinuesAtWrapUpTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = native.NativeRoomServiceTests.asyncSetUp
    asyncTearDown = native.NativeRoomServiceTests.asyncTearDown
    handler = native.NativeRoomServiceTests.handler
    create = native.NativeRoomServiceTests.create
    settle = native.NativeRoomServiceTests.settle

    def partner(self, calls, wrap_ups):
        """The first wrap-up finds the goal unmet and adds T3; the second finds it met."""
        def handler(agent, context, cwd):
            phase, board, task = context["job"]["job_phase"], context["team"], context["task"]
            calls.append((phase, agent, task["id"] if task else None, context["job"]["run_id"]))
            if phase in {"plan", "coordinate"}:
                if agent == board["plan_author"] and not board["tasks"]:
                    return native.native_reply(context, [proposal("T1", "main.py"), proposal("T2", "notes.md")])
                return native.native_reply(context)
            if phase == "user":
                return native.native_reply(context)
            if phase == "work":
                path = task["write_paths"][0]
                (cwd / path).write_text("changed by " + task["id"] + "\n")
                return native.native_reply(context, [{"type": "complete", "task_id": task["id"], "result": "Changed " + path + "."}])
            if phase == "review":
                return native.native_reply(context, [{"type": "review", "task_id": task["id"], "verdict": "accept",
                                                      "reason": "Read the delivered file."}])
            if phase == "checkpoint":
                wrap_ups.append(sorted(item["id"] for item in board["tasks"]))
                if len(wrap_ups) == 1:
                    return native.native_reply(context, [
                        {"type": "checkpoint", "decision": "continue", "summary": "The goal also needs helper.py; not met yet.",
                         "next_goal": None, "scope_reference": context["objective"]["original_goal"], "question": None},
                        proposal("T3", "helper.py", ["T1"])])
                return native.native_reply(context, [{"type": "checkpoint", "decision": "complete", "summary": "Goal met.",
                    "next_goal": None, "scope_reference": context["objective"]["original_goal"], "question": None}])
            if phase == "checkpoint_review":
                return native.native_reply(context, [{"type": "checkpoint_review", "verdict": "accept", "reason": "Matches.",
                    "proposal_digest": context["objective"]["checkpoint_proposal"]["proposal_digest"]}])
            self.fail(phase)
        return handler

    async def test_an_unmet_goal_gets_more_tasks_in_the_same_round_and_only_a_met_goal_is_checked(self):
        # Catches the old forced cycle: every finished board went through a checkpoint, a review of that
        # checkpoint and, for an unmet goal, a new stage the whole team planned again.
        calls, wrap_ups = [], []
        self.fake.handler = self.partner(calls, wrap_ups)
        created = await self.create()
        room = created["room"]["id"]
        await self.settle()
        final = await self.service.read_room(room)
        self.assertEqual(final["objective"]["status"], "complete", final["team"])
        self.assertEqual(wrap_ups, [["T1", "T2"], ["T1", "T2", "T3"]])
        self.assertEqual({task["id"]: task["status"] for task in final["team"]["tasks"]},
                         {"T1": "accepted", "T2": "accepted", "T3": "accepted"})
        # One round: no new run, no new stage, and nobody planned again.
        self.assertEqual(len({call[3] for call in calls}), 1)
        self.assertEqual(len(final["runs"]), 1)
        self.assertEqual(final["objective"]["stage"], 1)
        self.assertEqual(sorted(call[1] for call in calls if call[0] == "plan"), ["claude", "codex"])
        # The unmet wrap-up was not reviewed; the met one got exactly one completion check, by the other partner.
        self.assertEqual([call[:2] for call in calls if call[0] in {"checkpoint", "checkpoint_review"}],
                         [("checkpoint", "claude"), ("checkpoint", "claude"), ("checkpoint_review", "codex")])
        self.assertEqual(sorted(call[2] for call in calls if call[0] == "work"), ["T1", "T2", "T3"])
        added = [event for event in final["events"] if event["kind"] == "objective_round_extended"]
        self.assertEqual([([item["task_id"] for item in event["added"]], event["summary"], event["sender"]) for event in added],
                         [(["T3"], "The goal also needs helper.py; not met yet.", "claude")])
        self.assertEqual([event["kind"] for event in final["events"] if event["kind"] == "format_correction_queued"], [])

    async def test_tasks_next_to_a_met_goal_are_sent_back_and_never_join_the_board(self):
        # Catches tasks slipping onto the board with a complete: the goal would be reported done
        # while work for it was still being added.
        calls, wrap_ups = [], []
        handler = self.partner(calls, wrap_ups)

        def complete_with_a_task(agent, context, cwd):
            if context["job"]["job_phase"] != "checkpoint":
                return handler(agent, context, cwd)
            wrap_ups.append(agent)
            # The first reply says complete and still adds a task; the corrected one says complete alone.
            extra = [proposal("T3", "helper.py")] if len(wrap_ups) == 1 else []
            return native.native_reply(context, [
                {"type": "checkpoint", "decision": "complete", "summary": "Goal met.", "next_goal": None,
                 "scope_reference": context["objective"]["original_goal"], "question": None}] + extra)

        self.fake.handler = complete_with_a_task
        room = (await self.create())["room"]["id"]
        await self.settle()
        final = await self.service.read_room(room)
        self.assertEqual(final["objective"]["status"], "complete", final["team"])
        self.assertEqual([task["id"] for task in final["team"]["tasks"]], ["T1", "T2"])
        self.assertEqual([event["code"] for event in final["events"] if event["kind"] == "format_correction_queued"],
                         ["invalid_objective_checkpoint"])
        self.assertEqual([event for event in final["events"] if event["kind"] == "objective_round_extended"], [])


if __name__ == "__main__":
    unittest.main()
