"""Work starts on the plan author's list; nobody confirms it, and a block for the team is handled on its own.

Real SQLite task boards, private trees and the real native room service; provider transport is fake.
"""
import unittest

from tests import test_native_room_service as native


def proposal(task_id, path, dependencies=()):
    return {"type": "propose", "id": task_id, "title": "Task " + task_id, "description": "Change " + path + ".",
            "acceptance": path + " is changed.", "dependencies": list(dependencies), "write_paths": [path],
            "capability": "python"}


class PlanWithoutConfirmationsTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = native.NativeRoomServiceTests.asyncSetUp
    asyncTearDown = native.NativeRoomServiceTests.asyncTearDown
    handler = native.NativeRoomServiceTests.handler
    create = native.NativeRoomServiceTests.create
    settle = native.NativeRoomServiceTests.settle

    def partner(self, calls, *, block_first=False):
        """claude writes the plan and never confirms it; codex never confirms anything."""
        blocked = []

        def handler(agent, context, cwd):
            phase, board, task = context["job"]["job_phase"], context["team"], context["task"]
            calls.append((phase, agent, task["id"] if task else None))
            if phase in {"plan", "coordinate"}:
                if agent == board["plan_author"] and not board["tasks"]:
                    return native.native_reply(context, [proposal("T1", "main.py"), proposal("T2", "notes.md")])
                return native.native_reply(context)
            if phase == "user":
                ids = {item["id"] for item in board["tasks"]}
                if "T3" not in ids and any(item["id"] == "T1" and item["status"] == "blocked" for item in board["tasks"]):
                    return native.native_reply(context, [proposal("T3", "helper.py")])
                return native.native_reply(context)
            if phase == "work":
                if block_first and task["id"] == "T1" and not blocked:
                    blocked.append(agent)
                    return native.native_reply(context, [{"type": "block", "task_id": "T1", "cause": "coordination_required",
                        "reason": "T1 needs a shared helper module that no task writes yet."}])
                path = task["write_paths"][0]
                (cwd / path).write_text("changed by " + task["id"] + "\n")
                return native.native_reply(context, [{"type": "complete", "task_id": task["id"], "result": "Changed " + path + "."}])
            if phase == "review":
                return native.native_reply(context, [{"type": "review", "task_id": task["id"], "verdict": "accept",
                                                      "reason": "Read the delivered file."}])
            if phase == "checkpoint":
                return native.native_reply(context, [{"type": "checkpoint", "decision": "complete", "summary": "Done.",
                    "next_goal": None, "scope_reference": context["objective"]["original_goal"], "question": None}])
            if phase == "checkpoint_review":
                return native.native_reply(context, [{"type": "checkpoint_review", "verdict": "accept", "reason": "Matches.",
                    "proposal_digest": context["objective"]["checkpoint_proposal"]["proposal_digest"]}])
            self.fail(phase)
        return handler

    async def test_work_starts_on_the_authors_list_without_anyone_confirming_it(self):
        # Catches the old rule: every planner had to plan_ready the exact revision, so a partner that
        # never confirmed got coordinate calls, a repair call, and then stopped the room (team_plan_stalled).
        calls = []
        self.fake.handler = self.partner(calls)
        room = (await self.create())["room"]["id"]
        await self.settle()
        final = await self.service.read_room(room)
        self.assertEqual(final["objective"]["status"], "complete", final["team"])
        self.assertEqual([task["status"] for task in final["team"]["tasks"]], ["accepted", "accepted"])
        self.assertEqual([call for call in calls if call[0] == "coordinate"], [])
        self.assertEqual(sorted(call[:2] for call in calls if call[0] == "plan"), [("plan", "claude"), ("plan", "codex")])
        self.assertEqual(sorted(call[2] for call in calls if call[0] == "work"), ["T1", "T2"])
        kinds = [event["kind"] for event in final["events"]]
        self.assertNotIn("coordination_repair_queued", kinds)
        self.assertEqual([event for event in final["events"] if event.get("code") == "team_plan_stalled"], [])

    async def test_a_block_for_the_team_goes_to_one_partner_and_the_board_never_returns_to_planning(self):
        # Catches the old whole-team replan: a coordination_required block put the team back in planning,
        # raised the revision and asked every planner to confirm the board again.
        calls = []
        self.fake.handler = self.partner(calls, block_first=True)
        room = (await self.create())["room"]["id"]
        await self.settle()
        final = await self.service.read_room(room)
        self.assertEqual(final["objective"]["status"], "complete", final["team"])
        tasks = {task["id"]: task for task in final["team"]["tasks"]}
        self.assertEqual({key: task["status"] for key, task in tasks.items()},
                         {"T1": "accepted", "T2": "accepted", "T3": "accepted"})
        self.assertEqual(tasks["T1"]["dependencies"], ["T3"])
        kinds = [event["kind"] for event in final["events"]]
        self.assertNotIn("internal_replan_started", kinds)
        self.assertEqual(kinds.count("blocked_tasks_offered"), 1)
        self.assertEqual([call for call in calls if call[0] == "coordinate"], [])
        self.assertEqual(final["team"]["revision"], 1)
        # T1 went back to work only after its new prerequisite was delivered.
        works = [call[2] for call in calls if call[0] == "work"]
        self.assertLess(works.index("T3"), len(works) - 1 - works[::-1].index("T1"))


if __name__ == "__main__":
    unittest.main()
