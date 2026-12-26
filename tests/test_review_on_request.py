"""Every result moves from self-check to another partner or a fresh-session review.

request_review is only a legacy hint. Without an available independent reviewer, the task stays
in review instead of accepting its own same-session check. Real SQLite task boards, private trees
and the real native room service; provider transport is fake.
"""
import json
import unittest
from uuid import uuid4

from tests import test_native_room_service as native


def proposal(task_id, path):
    return {"type": "propose", "id": task_id, "title": "Task " + task_id, "description": "Change " + path + ".",
            "acceptance": path + " is changed.", "dependencies": [], "write_paths": [path], "capability": "python"}


class ReviewOnRequestTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = native.NativeRoomServiceTests.asyncSetUp
    asyncTearDown = native.NativeRoomServiceTests.asyncTearDown
    settle = native.NativeRoomServiceTests.settle
    handler = native.NativeRoomServiceTests.handler

    def partner(self, calls, requests):
        """requests: task id -> the request_review value its complete carries."""
        def handler(agent, context, cwd):
            phase, board, task = context["job"]["job_phase"], context["team"], context["task"]
            calls.append((phase, agent, task["id"] if task else None))
            if phase in {"plan", "coordinate"}:
                if agent == board["plan_author"] and not board["tasks"]:
                    return native.native_reply(context, [proposal(task_id, path) for task_id, path in
                                                         (("T1", "main.py"), ("T2", "notes.md"))[:len(requests)]])
                return native.native_reply(context)
            if phase == "work":
                path = task["write_paths"][0]
                (cwd / path).write_text("changed by " + task["id"] + "\n")
                return native.native_reply(context, [{"type": "complete", "task_id": task["id"], "result": "Changed " + path + ".",
                                                      "request_review": requests[task["id"]]}])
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

    async def room(self, participants, *, objective):
        created = await self.service.create_room(
            "Update the existing value and preserve notes.", participants[0], str(uuid4()), mode="native_project",
            project_id=self.registration["project"]["id"], participants=participants, work_mode="build",
            runtime_settings={"permission": "full_access", "members": {}},
            **({"execution_policy": {"mode": "autonomous"}} if objective else {}))
        await self.settle()
        return await self.service.read_room(created["room"]["id"])

    async def test_a_lone_partner_without_a_goal_also_moves_self_check_to_a_fresh_review(self):
        # Self-check is never the final state, even without a goal or an explicit review request.
        calls = []
        self.fake.handler = self.partner(calls, {"T1": None})
        self.service.store.parallel_limits = lambda: {"claude": 3}
        final = await self.room(["claude"], objective=False)
        self.assertIsNone(final["objective"])
        self.assertEqual([(task["id"], task["status"], task["review_kind"]) for task in final["team"]["tasks"]],
                         [("T1", "accepted", "clone_review")])
        self.assertEqual([call[0] for call in calls if call[0] in {"work", "review"}], ["work", "review"])
        jobs = self.service.store.snapshot(final["room"]["id"], events=False)["jobs"]
        self.assertEqual([(job["kind"], job["provider"]) for job in jobs if job["kind"] in {"team_work", "team_review"}],
                         [("team_work", "claude"), ("team_review", "claude~x2")])
        self.assertEqual(final["team"]["phase"], "ready_for_user")

    async def test_a_lone_partner_that_asks_for_a_review_gets_another_session_of_its_own(self):
        # Catches a requested review waiting for a partner that is not there, or the same session
        # that made the result reviewing it.
        calls = []
        self.fake.handler = self.partner(calls, {"T1": True})
        self.service.store.parallel_limits = lambda: {"claude": 3}  # the product's default: three sessions at once
        final = await self.room(["claude"], objective=False)
        self.assertEqual([(task["id"], task["status"], task["review_kind"]) for task in final["team"]["tasks"]],
                         [("T1", "accepted", "clone_review")])
        self.assertEqual([call for call in calls if call[0] in {"work", "review"}],
                         [("work", "claude", "T1"), ("review", "claude", "T1")])
        # What leaves the host reads as the partner; inside, the review ran in a second session of it.
        jobs = self.service.store.snapshot(final["room"]["id"], events=False)["jobs"]
        self.assertEqual([(job["kind"], job["provider"]) for job in jobs if job["kind"] in {"team_work", "team_review"}],
                         [("team_work", "claude"), ("team_review", "claude~x2")])
        self.assertEqual(final["team"]["phase"], "ready_for_user")

    async def test_the_only_partner_still_available_uses_a_fresh_session_for_a_requested_review(self):
        calls = []
        partner = self.partner(calls, {"T1": True})
        def handler(agent, context, cwd):
            if context["job"]["job_phase"] == "work":
                with self.service.store._connection(write=True) as db:
                    db.execute("UPDATE members SET status='needs_user' WHERE room_id=? AND provider='codex'", (created_room_id,))
                    db.execute("UPDATE objectives SET retired_json=? WHERE room_id=?",
                               (json.dumps({"codex": {"reason": "agent_quota_exhausted", "cleanup_confirmed": True}}), created_room_id))
            return partner(agent, context, cwd)
        self.fake.handler = handler
        self.service.store.parallel_limits = lambda: {"claude": 3, "codex": 3}
        created = await self.service.create_room(
            "Update the existing value and preserve notes.", "claude", str(uuid4()), mode="native_project",
            project_id=self.registration["project"]["id"], participants=["claude", "codex"], work_mode="build",
            runtime_settings={"permission": "full_access", "members": {}}, execution_policy={"mode": "autonomous"})
        created_room_id = created["room"]["id"]
        await self.settle()
        final = await self.service.read_room(created_room_id)
        self.assertEqual([(task["status"], task["review_kind"]) for task in final["team"]["tasks"]],
                         [("accepted", "clone_review")])
        jobs = self.service.store.snapshot(created_room_id, events=False)["jobs"]
        self.assertEqual([(job["kind"], job["provider"]) for job in jobs if job["kind"] in {"team_work", "team_review"}],
                         [("team_work", "claude"), ("team_review", "claude~x2")])

    async def test_every_result_gets_an_independent_review_whether_or_not_the_author_asked(self):
        calls = []
        self.fake.handler = self.partner(calls, {"T1": True, "T2": False})
        final = await self.room(["claude", "codex"], objective=True)
        self.assertEqual(final["objective"]["status"], "complete", final["team"])
        tasks = {task["id"]: task for task in final["team"]["tasks"]}
        self.assertEqual({key: (task["status"], task["review_kind"]) for key, task in tasks.items()},
                         {"T1": ("accepted", "independent_review"), "T2": ("accepted", "independent_review")})
        reviews = [call for call in calls if call[0] == "review"]
        self.assertEqual({call[2] for call in reviews}, {"T1", "T2"})
        self.assertTrue(all(call[1] != tasks[call[2]]["owner"] for call in reviews))

    async def test_without_a_fresh_session_the_result_waits_then_resumes_with_capacity(self):
        calls = []
        self.fake.handler = self.partner(calls, {"T1": False})
        self.service.store.parallel_limits = lambda: {"claude": 1}
        waiting = await self.room(["claude"], objective=False)
        room_id = waiting["room"]["id"]
        self.assertEqual([(task["status"], task["review_kind"], task["reviewer"]) for task in waiting["team"]["tasks"]],
                         [("review", "independent_review", None)])
        self.assertEqual([call for call in calls if call[0] in {"work", "review"}], [("work", "claude", "T1")])
        self.assertFalse(any(job["status"] in {"queued", "working"} for job in waiting["jobs"]))
        # Catches the room reading "partners are making progress" for good while nothing can move.
        outcome = waiting["collaboration"]["outcome"]
        self.assertEqual((outcome["state"], outcome["waiting_on"]), ("needs_user", "reviewer"))
        self.assertIn("」做完了，但现在没人能检查", outcome["reason"])
        self.assertIn("最多同时做", outcome["next_action"])
        await self.service.expire_tasks()
        await self.settle()
        self.assertEqual(len([call for call in calls if call[0] == "review"]), 0, "still nobody: no call is made")

        # Nothing but the host's own regular look tells the room that somebody can review now.
        self.service.store.parallel_limits = lambda: {"claude": 3}
        clock = self.service.clock
        self.service.clock = lambda: clock() + 30
        await self.service.expire_tasks()
        await self.settle()
        final = await self.service.read_room(room_id)
        self.assertEqual([(task["status"], task["review_kind"]) for task in final["team"]["tasks"]],
                         [("accepted", "clone_review")])
        self.assertEqual([call for call in calls if call[0] in {"work", "review"}],
                         [("work", "claude", "T1"), ("review", "claude", "T1")])
        self.assertNotIn("waiting_on", final["collaboration"]["outcome"])

    async def test_a_legacy_same_session_acceptance_returns_to_independent_review(self):
        calls = []
        partner = self.partner(calls, {"T1": None})
        legacy = True

        def handler(agent, context, cwd):
            nonlocal legacy
            if context["job"]["job_phase"] == "review" and legacy:
                legacy = False
                with self.service.store._connection(write=True) as db:
                    db.execute("UPDATE shared_tasks SET owner=(SELECT provider FROM jobs WHERE id=?),"
                               "review_kind='self_check' WHERE room_id=? AND id='T1'",
                               (context["job"]["id"], created["room"]["id"]))
            return partner(agent, context, cwd)

        self.fake.handler = handler
        self.service.store.parallel_limits = lambda: {"claude": 3}
        created = await self.service.create_room(
            "Update the existing value and preserve notes.", "claude", str(uuid4()), mode="native_project",
            project_id=self.registration["project"]["id"], participants=["claude"], work_mode="build",
            runtime_settings={"permission": "full_access", "members": {}})
        await self.settle()
        final = await self.service.read_room(created["room"]["id"])
        self.assertEqual([(task["status"], task["review_kind"]) for task in final["team"]["tasks"]],
                         [("accepted", "clone_review")])
        jobs = self.service.store.snapshot(created["room"]["id"], events=False)["jobs"]
        self.assertEqual([(job["kind"], job["provider"]) for job in jobs if job["kind"] in {"team_work", "team_review"}],
                         [("team_work", "claude"), ("team_review", "claude~x2"), ("team_review", "claude")])


if __name__ == "__main__":
    unittest.main()
