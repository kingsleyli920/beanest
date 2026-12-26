import concurrent.futures
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from local_agent_coordinator.room_store import RoomError, RoomStore


def proposal(task_id, *, dependencies=None, paths=None, capability="text"):
    return {"type": "propose", "id": task_id, "title": "Deliver " + task_id,
            "description": "Implement a small independently reviewable part.",
            "acceptance": "A peer checks the concrete result and its evidence.",
            "dependencies": dependencies or [], "write_paths": paths or [], "capability": capability}


class TeamStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "rooms.sqlite3"
        self.now = 1000.0
        self.store = RoomStore(self.path, clock=lambda: self.now)

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def room(self, **kwargs):
        return self.store.create_room("A shared deliverable", "claude", str(uuid4()), collaboration=True, **kwargs)[0]

    def finish(self, job, commands, **kwargs):
        self.assertTrue(self.store.prevalidate_team_result(job["id"], commands))
        self.store.finish_job(job["id"], message="Concrete response", team_commands=commands, **kwargs)

    def task(self, room_id, task_id):
        return next(task for task in self.store.snapshot(room_id)["team"]["tasks"] if task["id"] == task_id)

    def plan(self, *, dependency=False, paths=False):
        room_id = self.room()
        author = self.store.claim(room_id, "claude")
        peer = self.store.claim(room_id, "codex")
        self.finish(author, [proposal("main", paths=["main.py"] if paths else []),
                             proposal("tests", dependencies=["main"] if dependency else [], paths=["test_main.py"] if paths else []),
                             {"type": "claim", "task_id": "main"}, {"type": "plan_ready"}])
        # The author's list starts work at once; the peer's plan call ends after that and confirms nothing.
        self.assertEqual(self.store.snapshot(room_id)["team"]["phase"], "working")
        self.finish(peer, [{"type": "claim", "task_id": "tests"}, {"type": "plan_ready"}])
        self.assertEqual(self.store.snapshot(room_id)["team"]["phase"], "working")
        return room_id

    def assertCode(self, expected, operation):
        with self.assertRaises(RoomError) as error:
            operation()
        self.assertEqual(error.exception.code, expected)

    def test_the_authors_list_starts_work_and_planning_claims_reserve_nothing(self):
        # Catches work waiting for every planner to confirm the list, or a claim made while planning reserving a task.
        self.store.close()
        self.store = RoomStore(self.path, clock=lambda: self.now,
            agents={"claude":"Claude", "kimi":"Kimi", "codex":"Codex"})
        room_id = self.room()
        plans = {provider:self.store.claim(room_id, provider) for provider in ("claude", "kimi", "codex")}
        self.finish(plans["claude"], [proposal("T1"), proposal("T2"),
            proposal("T3", dependencies=["T1", "T2"]),
            {"type":"claim", "task_id":"T2"}, {"type":"plan_ready"}])
        self.assertEqual(self.store.snapshot(room_id)["team"]["phase"], "working")
        self.finish(plans["codex"], [{"type":"claim", "task_id":"T3"}, {"type":"plan_ready"}])
        self.finish(plans["kimi"], [{"type":"claim", "task_id":"T1"}])
        queued = self.store.snapshot(room_id)
        self.assertFalse(any(job["kind"] == "team_coordinate" for job in queued["jobs"]))
        self.assertEqual(sum(job["kind"] == "team_work" and job["status"] == "queued" for job in queued["jobs"]), 2)
        # Members take ready tasks in plan order as they free up; T3 waits for both.
        self.assertEqual(self.store.claim(room_id, "claude")["team"]["task_id"], "T1")
        self.assertEqual(self.store.claim(room_id, "codex")["team"]["task_id"], "T2")
        self.assertIsNone(self.store.claim(room_id, "kimi"))
        self.assertEqual((self.task(room_id, "T3")["owner"], self.task(room_id, "T3")["dependencies"]), (None, ["T1", "T2"]))

    def test_a_planner_who_proposed_nothing_gets_work_not_a_confirmation_call(self):
        # Catches a peer being asked to confirm the author's list before it may work.
        room_id = self.room()
        author, peer = self.store.claim(room_id, "claude"), self.store.claim(room_id, "codex")
        self.finish(author, [proposal("first"), proposal("second"),
            {"type":"claim", "task_id":"first"}, {"type":"plan_ready"}])
        self.finish(peer, [])
        work = self.store.claim(room_id, "codex")
        self.assertEqual((work["kind"], work["team"]["task_id"]), ("team_work", "second"))
        self.assertFalse(any(job["kind"] == "team_coordinate" for job in self.store.snapshot(room_id)["jobs"]))

    def test_opt_in_limits_idempotency_and_legacy_compatibility(self):
        room_id, fresh = self.store.create_room("Goal", "all", "team-key", collaboration=True, mode="python_artifacts")
        self.assertTrue(fresh)
        self.assertEqual(self.store.create_room("Goal", "all", "team-key", collaboration=True, mode="python_artifacts"), (room_id, False))
        snapshot = self.store.snapshot(room_id)
        self.assertEqual(snapshot["budget"], {"used": 0, "limit": None, "deadline": None})
        self.assertEqual(snapshot["team"]["plan_author"], "claude")
        self.assertEqual([job["kind"] for job in snapshot["jobs"]], ["team_plan", "team_plan"])
        old, _ = self.store.create_room("Old room", "claude", "legacy-key")
        self.assertIsNone(self.store.snapshot(old)["team"])
        self.assertIsNone(self.store.snapshot(old)["budget"]["limit"])
        listed = {room["id"]: room for room in self.store.list_rooms()["rooms"]}
        self.assertTrue(listed[room_id]["collaboration"])
        self.assertNotIn("collaboration", listed[old])
        self.assertCode("request_conflict", lambda: self.store.create_room("Goal", "claude", "team-key"))
        self.assertCode("project_requires_first_author", lambda: self.store.create_room("Old", "all", "old-project", mode="python_artifacts"))

    def test_new_tasks_have_no_call_or_time_budget(self):
        self.store.close()
        self.store = RoomStore(self.path, clock=lambda: self.now)
        room_id = self.room()
        expected = {"used": 0, "limit": None, "deadline": None}
        self.assertEqual(self.store.snapshot(room_id)["budget"], expected)
        with self.store._connection() as db:
            row = db.execute("SELECT call_limit,deadline FROM rooms WHERE id=?", (room_id,)).fetchone()
            self.assertEqual(tuple(row), (0, 0))
        legacy_id, _ = self.store.create_room("Legacy defaults", "claude", "legacy-budget")
        self.assertEqual(self.store.snapshot(legacy_id)["budget"],
                         {"used": 0, "limit": None, "deadline": None})

    def test_new_budget_configuration_does_not_reset_an_idempotent_room(self):
        original, _ = self.store.create_room("Existing team", "all", "frozen-team", collaboration=True)
        before = self.store.snapshot(original)
        self.store.close()
        self.now += 300
        self.store = RoomStore(self.path, clock=lambda: self.now)
        self.assertEqual(self.store.create_room("Existing team", "all", "frozen-team", collaboration=True),
                         (original, False))
        after = self.store.snapshot(original)
        self.assertEqual(after["budget"], before["budget"])
        self.assertEqual(after["jobs"], before["jobs"])
        fresh = self.room()
        self.assertEqual(self.store.snapshot(fresh)["budget"],
                         {"used": 0, "limit": None, "deadline": None})

    def test_store_takes_no_call_count_or_time_budget(self):
        # Catches the dead team_max_calls (2-32) / team_timeout (<= 7200 s) settings coming back.
        invalid_path = self.path.parent / "invalid.sqlite3"
        for field in ("max_calls", "room_timeout", "team_max_calls", "team_timeout"):
            with self.subTest(field=field), self.assertRaises(TypeError):
                RoomStore(invalid_path, **{field: 1})
            self.assertFalse(invalid_path.exists())
        minimum = RoomStore(invalid_path, clock=lambda: self.now)
        try:
            room_id, _ = minimum.create_room("Minimum bounded team", "all", "minimum", collaboration=True)
            self.assertEqual(minimum.snapshot(room_id)["budget"],
                             {"used": 0, "limit": None, "deadline": None})
            author = minimum.claim(room_id, "claude")
            peer = minimum.claim(room_id, "codex")
            minimum.finish_job(author["id"], message="Proposed bounded work.", team_commands=[
                proposal("main"), {"type": "claim", "task_id": "main"}, {"type": "plan_ready"}])
            minimum.finish_job(peer["id"], message="The budget is exhausted.", team_commands=[])
            saved = minimum.snapshot(room_id)
            self.assertEqual(saved["budget"]["used"], 2)
            self.assertIsNone(saved["team"]["stop_reason"])
            self.assertTrue(any(job["status"] == "queued" for job in saved["jobs"]))
        finally:
            minimum.close()

    def test_an_early_plan_ready_is_only_a_record_and_the_list_starts_work(self):
        # Catches a confirmation sent before the list holding work back, or the list waiting to be confirmed again.
        room_id = self.room()
        author = self.store.claim(room_id, "claude")
        peer = self.store.claim(room_id, "codex")
        self.finish(peer, [{"type": "plan_ready"}])
        self.assertEqual(self.store.snapshot(room_id)["team"]["phase"], "planning")
        self.finish(author, [proposal("main"), {"type": "claim", "task_id": "main"}, {"type": "plan_ready"}])
        snapshot = self.store.snapshot(room_id)
        self.assertEqual(snapshot["team"]["phase"], "working")
        self.assertEqual([(job["provider"], job["kind"]) for job in snapshot["jobs"] if job["status"] == "queued"],
                         [("claude", "team_work")])

    def test_distinct_tasks_execute_in_parallel_with_member_singleflight(self):
        room_id = self.plan(paths=True)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda provider: self.store.claim(room_id, provider), ["claude", "claude", "codex", "codex"]))
        claimed = [job for job in results if job]
        self.assertEqual(len(claimed), 2)
        self.assertEqual({job["team"]["task_id"] for job in claimed}, {"main", "tests"})
        self.assertEqual([self.task(room_id, task)["status"] for task in ("main", "tests")], ["working", "working"])
        before = len(self.store.snapshot(room_id)["jobs"])
        for _ in range(3):
            self.store.reconcile_team(room_id)
        self.assertEqual(len(self.store.snapshot(room_id)["jobs"]), before)

    def test_independent_exact_version_reviews_are_required_for_ready_for_user(self):
        room_id = self.plan(paths=True)
        left, right = self.store.claim(room_id, "claude"), self.store.claim(room_id, "codex")
        self.finish(left, [{"type": "complete", "task_id": "main", "result": "Main implementation"}],
                    artifact_revision=1, artifact_digest="a" * 64, artifact_files=[{"path": "main.py", "sha256": "b" * 64}])
        self.assertEqual(self.task(room_id, "main")["status"], "review")
        self.assertNotEqual(self.store.snapshot(room_id)["room"]["status"], "ready_for_user")
        self.finish(right, [{"type": "complete", "task_id": "tests", "result": "Independent tests"}], artifact_revision=2, artifact_digest="c" * 64)
        reviews = [self.store.claim(room_id, provider) for provider in ("claude", "codex")]
        self.assertTrue(all(job["kind"] == "team_review" for job in reviews))
        for job in reviews:
            task_id = job["team"]["task_id"]
            self.assertNotEqual(self.task(room_id, task_id)["owner"], job["provider"])
            self.finish(job, [{"type": "review", "task_id": task_id, "verdict": "accept", "reason": "Checked exact result and file hashes."}])
        snapshot = self.store.snapshot(room_id)
        self.assertEqual(snapshot["room"]["status"], "ready_for_user")
        self.assertTrue(all(task["status"] == "accepted" for task in snapshot["team"]["tasks"]))
        self.assertEqual(self.task(room_id, "main")["result_files"], [{"path": "main.py", "sha256": "b" * 64}])
        self.assertFalse(any(job["kind"] in {"feedback", "review"} for job in snapshot["jobs"]))

    def test_dependency_waits_for_acceptance_not_merely_result(self):
        # Catches a dependent task starting on a result nobody has accepted yet.
        room_id = self.plan(dependency=True)
        self.assertIsNone(self.store.claim(room_id, "codex"))
        work = self.store.claim(room_id, "claude")
        self.finish(work, [{"type": "complete", "task_id": "main", "result": "Main"}])
        self.assertEqual(self.task(room_id, "tests")["status"], "open", "a result under review does not release its dependents")
        review = self.store.claim(room_id, "codex")
        self.assertEqual(review["kind"], "team_review")
        self.finish(review, [{"type": "review", "task_id": "main", "verdict": "accept", "reason": "Checked"}])
        # Both are free now; the partner who did main continues the chain.
        next_job = self.store.claim(room_id, "claude")
        self.assertEqual((next_job["kind"], next_job["team"]["task_id"]), ("team_work", "tests"))
        self.assertIsNone(self.store.claim(room_id, "codex"))

    def test_help_is_bound_and_resumes_owner_once(self):
        room_id = self.plan(dependency=True)
        work = self.store.claim(room_id, "claude")
        self.finish(work, [{"type": "request_help", "task_id": "main", "to": "codex", "capability": "text", "text": "Check the edge case."}])
        self.assertEqual(self.task(room_id, "main")["status"], "waiting_peer")
        help_job = self.store.claim(room_id, "codex")
        self.assertEqual(help_job["kind"], "team_help")
        self.finish(help_job, [])
        resumed = self.store.claim(room_id, "claude")
        self.assertEqual((resumed["kind"], resumed["team"]["task_id"]), ("team_work", "main"))
        self.assertEqual(self.task(room_id, "main")["help_result"], "Concrete response")

    def test_unavailable_image_help_blocks_without_fake_dispatch(self):
        room_id = self.plan(dependency=True)
        work = self.store.claim(room_id, "claude")
        self.finish(work, [{"type": "request_help", "task_id": "main", "to": "codex", "capability": "image", "text": "Render the sprite."}])
        task = self.task(room_id, "main")
        self.assertEqual((task["status"], task["blocked_reason"], task["help_text"]), ("blocked", "capability_unavailable", "Render the sprite."))
        self.assertIsNone(self.store.claim(room_id, "codex"))
        self.assertEqual(self.store.snapshot(room_id)["room"]["status"], "needs_user")

    def test_empty_queue_and_untakeable_tasks_do_not_complete_or_loop(self):
        # Catches ready work nobody in the room can take either looping or passing as done.
        self.store.task_capabilities = lambda provider: ()
        room_id = self.room()
        author = self.store.claim(room_id, "claude")
        self.finish(author, [proposal("main"), {"type": "plan_ready"}])
        self.finish(self.store.claim(room_id, "codex"), [])
        for provider in ("claude", "codex"):
            self.assertIsNone(self.store.claim(room_id, provider), "nobody is asked to confirm a list nobody can do")
        count = len(self.store.snapshot(room_id)["jobs"])
        for _ in range(4):
            self.store.reconcile_team(room_id)
        snapshot = self.store.snapshot(room_id)
        self.assertEqual(len(snapshot["jobs"]), count)
        self.assertEqual(snapshot["room"]["status"], "needs_user")
        self.assertEqual(snapshot["team"]["phase"], "stopped")
        self.assertEqual(snapshot["team"]["stop_reason"], "team_plan_stalled")

    def test_five_tasks_need_no_confirmation_and_go_out_as_members_free_up(self):
        # Catches work waiting for every task to have an owner, or the pool handing out more than one task per member.
        room_id = self.room()
        author, peer = self.store.claim(room_id, "claude"), self.store.claim(room_id, "codex")
        self.finish(author, [*[proposal(f"part{number}") for number in range(5)], {"type": "plan_ready"}])
        self.finish(peer, [])
        snapshot = self.store.snapshot(room_id)
        self.assertEqual(snapshot["team"]["phase"], "working")
        self.assertEqual({task["id"]: (task["owner"], task["status"]) for task in snapshot["team"]["tasks"]},
                         {"part0": ("claude", "assigned"), "part1": ("codex", "assigned"), "part2": (None, "open"),
                          "part3": (None, "open"), "part4": (None, "open")})
        count = len(snapshot["jobs"])
        for _ in range(3):
            self.store.snapshot(room_id)
            self.store.list_rooms()
            self.store.reconcile_team(room_id)
        self.assertEqual(len(self.store.snapshot(room_id)["jobs"]), count)
        work = self.store.claim(room_id, "codex")
        self.finish(work, [{"type": "complete", "task_id": "part1", "result": "Part one"}])
        # codex is free again (its review waits for busy claude), so it takes the next ready part.
        self.assertEqual(self.store.claim(room_id, "codex")["team"]["task_id"], "part2")

    def test_delayed_same_revision_plan_confirmation_is_safe_after_work_starts(self):
        # Catches a confirmation call that finishes after work began (as a newly invited member's does)
        # being refused as a plan change.
        room_id = self.plan()
        team = self.store._team
        with self.store._connection(write=True) as db:
            with patch.object(team, "_busy", return_value=False):
                self.assertTrue(team._queue(db, room_id, "claude", "coordinate", text="Confirm the plan."))
        work = self.store.claim(room_id, "claude")
        self.assertEqual(work["kind"], "team_work")
        self.finish(work, [{"type": "complete", "task_id": "main", "result": "Main"}])
        late = self.store.claim(room_id, "claude")
        self.assertEqual(late["kind"], "team_coordinate")
        before = self.store.snapshot(room_id)["events"][-1]["seq"]
        self.finish(late, [{"type": "plan_ready"}])
        snapshot = self.store.snapshot(room_id)
        self.assertEqual(snapshot["team"]["phase"], "working")
        self.assertFalse(any(event["kind"] == "warning" and event["seq"] > before for event in snapshot["events"]))
        self.assertEqual(next(member for member in snapshot["team"]["members"] if member["id"] == "claude")["plan_ready"], True)

    def test_a_peer_that_never_confirms_is_not_woken_and_nothing_stops(self):
        # Catches a member that never confirms being asked again, or the room stopping for a missing confirmation.
        room_id = self.room()
        author, peer = self.store.claim(room_id, "claude"), self.store.claim(room_id, "codex")
        self.finish(author, [*[proposal(f"part{number}") for number in range(5)], {"type": "plan_ready"}])
        self.finish(peer, [])
        snapshot = self.store.snapshot(room_id)
        self.assertEqual(snapshot["budget"]["used"], 2)
        self.assertIsNone(snapshot["team"]["stop_reason"])
        self.assertEqual([(job["provider"], job["kind"]) for job in snapshot["jobs"] if job["status"] == "queued"],
                         [("claude", "team_work"), ("codex", "team_work")])
        for _ in range(4):
            self.store.snapshot(room_id)
            self.store.list_rooms()
            self.store.reconcile_team(room_id)
        after = self.store.snapshot(room_id)
        self.assertEqual(after["jobs"], snapshot["jobs"])
        self.assertFalse(any(event["kind"] in {"warning", "coordination_repair_queued"} for event in after["events"]))

    def test_dependent_work_waits_without_any_confirmation_or_repair_call(self):
        # Catches dependent work starting early, or a repair call asking someone to confirm.
        room_id = self.room()
        author, peer = self.store.claim(room_id, "claude"), self.store.claim(room_id, "codex")
        self.finish(author, [proposal("code"), proposal("summary", dependencies=["code"]), {"type": "plan_ready"}])
        self.finish(peer, [])
        snapshot = self.store.snapshot(room_id)
        self.assertEqual(snapshot["team"]["phase"], "working")
        self.assertEqual((self.task(room_id, "code")["owner"], self.task(room_id, "summary")["owner"]), ("claude", None))
        self.assertEqual(self.store.claim(room_id, "claude")["kind"], "team_work")
        self.assertIsNone(self.store.claim(room_id, "codex"), "dependent work must still wait")
        self.assertEqual(sum(event["kind"] == "coordination_repair_queued" for event in snapshot["events"]), 0)

    def test_existing_team_member_schema_gains_signature_without_replaying_jobs(self):
        room_id = self.room()
        before = self.store.snapshot(room_id)
        with self.store._connection(write=True) as db:
            db.execute("ALTER TABLE team_members DROP COLUMN coordinated_signature")
        self.store.close()
        self.store = RoomStore(self.path, clock=lambda: self.now)
        with self.store._connection() as db:
            columns = {column[1] for column in db.execute("PRAGMA table_info(team_members)")}
            self.assertIn("coordinated_signature", columns)
            self.assertIn("coordinated_revision", columns)
        self.assertEqual(self.store.snapshot(room_id)["jobs"], before["jobs"])

    def test_proposal_rejects_cycles_and_unsafe_paths_atomically_but_not_a_shared_file(self):
        # Catches two independent tasks listing one file being refused (team_write_path_conflict):
        # write_paths are not a lock, and results changing one file are merged.
        room_id = self.room()
        job = self.store.claim(room_id, "claude")
        for expected, commands in [
            ("invalid_team_dependencies", [proposal("a", dependencies=["b"]), proposal("b", dependencies=["a"])]),
            ("invalid_team_task", [proposal("a", paths=["../escape.py"])]),
        ]:
            self.assertCode(expected, lambda: self.store.prevalidate_team_result(job["id"], commands))
            self.assertEqual(self.store.snapshot(room_id)["team"]["tasks"], [])
        shared = [proposal("a", paths=["one.py"]), proposal("b", paths=["ONE.py"]), {"type": "plan_ready"}]
        self.assertTrue(self.store.prevalidate_team_result(job["id"], shared))
        self.finish(job, shared)
        tasks = {task["id"]: task for task in self.store.snapshot(room_id)["team"]["tasks"]}
        self.assertEqual((tasks["a"]["write_paths"], tasks["b"]["write_paths"]), (["one.py"], ["ONE.py"]))
        self.assertEqual((tasks["a"]["dependencies"], tasks["b"]["dependencies"]), ([], []))

    def test_peer_cannot_change_plan_or_complete_unowned_task(self):
        room_id = self.room()
        peer = self.store.claim(room_id, "codex")
        self.assertCode("team_plan_locked", lambda: self.store.prevalidate_team_result(peer["id"], [proposal("rogue")]))
        self.assertCode("team_task_permission", lambda: self.store.prevalidate_team_result(peer["id"], [{"type": "complete", "task_id": "rogue", "result": "No"}]))

    def test_revision_requests_are_bounded_and_stale_review_rejected(self):
        room_id = self.plan(dependency=True)
        for attempt in range(2):
            work = self.store.claim(room_id, "claude")
            self.finish(work, [{"type": "complete", "task_id": "main", "result": "Candidate"}])
            review = self.store.claim(room_id, "codex")
            if attempt == 0:
                with self.store._connection(write=True) as db:
                    db.execute("UPDATE team_jobs SET result_version=0 WHERE job_id=?", (review["id"],))
                self.assertCode("team_result_changed", lambda: self.store.prevalidate_team_result(review["id"], [{"type": "review", "task_id": "main", "verdict": "accept", "reason": "stale"}]))
                with self.store._connection(write=True) as db:
                    db.execute("UPDATE team_jobs SET result_version=1 WHERE job_id=?", (review["id"],))
            self.finish(review, [{"type": "review", "task_id": "main", "verdict": "changes_requested", "reason": "A concrete correction is required."}])
        self.assertEqual(self.task(room_id, "main")["status"], "blocked")
        self.assertEqual(self.task(room_id, "main")["blocked_reason"], "team_revision_limit")
        self.assertIsNone(self.store.claim(room_id, "claude"))

    def test_cancel_gates_late_results_and_does_not_requeue(self):
        room_id = self.plan()
        job = self.store.claim(room_id, "claude")
        self.store.request_stop(room_id, "cancel_requested")
        self.assertFalse(self.store.prevalidate_team_result(job["id"], [{"type": "complete", "task_id": "main", "result": "late"}]))
        self.store.finish_stop(room_id, confirmed=True)
        self.store.reconcile_team(room_id)
        self.assertIsNone(self.store.claim(room_id, "codex"))
        self.assertEqual(self.store.snapshot(room_id)["team"]["phase"], "cancelled")

    def test_restart_freezes_tasks_and_preserves_frozen_plan(self):
        room_id = self.plan()
        self.store.claim(room_id, "claude")
        self.store.close()
        self.store = RoomStore(self.path, clock=lambda: self.now)
        self.store.recover()
        self.store.reconcile_team(room_id)
        snapshot = self.store.snapshot(room_id)
        self.assertEqual(snapshot["team"]["phase"], "interrupted")
        self.assertEqual(len(snapshot["team"]["tasks"]), 2)
        self.assertFalse(any(job["status"] in {"queued", "working"} for job in snapshot["jobs"]))
        interrupted_work = [job for job in snapshot["jobs"] if job["kind"] == "team_work"]
        self.assertEqual(len(interrupted_work), 2)
        self.assertTrue(all(job["status"] == "interrupted" for job in interrupted_work))
        self.assertIsNone(self.store.claim(room_id, "claude"))

    def test_unknown_stops_further_team_dispatch(self):
        room_id = self.plan()
        work = self.store.claim(room_id, "claude")
        self.store.finish_job(work["id"], error="invoke_failed", uncertain=True)
        self.store.reconcile_team(room_id)
        self.assertEqual(self.store.snapshot(room_id)["team"]["phase"], "unknown")
        self.assertIsNone(self.store.claim(room_id, "codex"))

    def test_sibling_cleanup_preserves_first_stop_reason(self):
        room_id = self.plan()
        left, right = self.store.claim(room_id, "claude"), self.store.claim(room_id, "codex")
        self.store.finish_job(left["id"], error="subscription_limit_reached")
        self.store.finish_job(right["id"], error="invoke_interrupted", uncertain=True)
        team = self.store.snapshot(room_id)["team"]
        self.assertEqual((team["phase"], team["stop_reason"]), ("stopped", "subscription_limit_reached"))
        self.store.finish_stop(room_id, confirmed=False, final_status="interrupted")
        team = self.store.snapshot(room_id)["team"]
        self.assertEqual((team["phase"], team["stop_reason"]), ("unknown", "subscription_limit_reached"))

    def test_old_stored_deadline_does_not_stop_useful_dispatch(self):
        room_id = self.plan()
        with self.store._connection(write=True) as db:
            db.execute("UPDATE rooms SET deadline=? WHERE id=?", (self.now + 1, room_id))
        self.now += 7201
        self.store.reconcile_team(room_id)
        snapshot = self.store.snapshot(room_id)
        self.assertIsNone(snapshot["team"]["stop_reason"])
        self.assertIsNotNone(self.store.claim(room_id, "claude"))
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT deadline FROM rooms WHERE id=?", (room_id,)).fetchone()[0], 1001)

    def test_competing_user_claims_keep_one_owner(self):
        # Catches two partners answering the user both taking the same open task.
        room_id = self.room()
        author, peer = self.store.claim(room_id, "claude"), self.store.claim(room_id, "codex")
        self.finish(author, [proposal("main"), proposal("docs", dependencies=["main"]), {"type": "plan_ready"}])
        self.finish(peer, [])
        self.assertEqual(self.store.snapshot(room_id)["team"]["phase"], "working")
        work = self.store.claim(room_id, "claude")
        self.finish(work, [{"type": "complete", "task_id": "main", "result": "Done"}])
        team = self.store._team
        # Both answer the same message; codex's queued review does not hold its answer back here.
        with patch.object(team, "_busy", return_value=False):
            self.assertTrue(self.store.send_message(room_id, "Who does the docs?", "all", str(uuid4())))
        left = self.store.claim(room_id, "claude")
        review = self.store.claim(room_id, "codex")
        self.assertEqual((left["kind"], review["kind"]), ("team_user", "team_review"))
        self.finish(review, [{"type": "review", "task_id": "main", "verdict": "accept", "reason": "Checked"}])
        self.assertEqual(self.task(room_id, "docs")["owner"], None, "both partners are busy, so docs stays in the pool")
        right = self.store.claim(room_id, "codex")
        self.assertEqual(right["kind"], "team_user")
        self.finish(left, [{"type": "claim", "task_id": "docs"}])
        self.finish(right, [{"type": "claim", "task_id": "docs"}])
        self.assertEqual(self.task(room_id, "docs")["owner"], "claude")
        warning = [event for event in self.store.snapshot(room_id)["events"] if event["kind"] == "warning" and event.get("task_id") == "docs"]
        self.assertEqual([event["code"] for event in warning], ["team_claim_conflict"])

    def test_an_unconfirmed_review_of_this_result_goes_to_another_available_peer_first(self):
        self.store.close()
        self.store = RoomStore(self.path, clock=lambda: self.now,
                               agents={"claude": "Claude", "codex": "Codex", "kimi": "Kimi"})
        room_id = self.room()
        plans = {provider: self.store.claim(room_id, provider) for provider in ("claude", "codex", "kimi")}
        self.finish(plans["claude"], [proposal("main"), {"type": "claim", "task_id": "main"}, {"type": "plan_ready"}])
        self.finish(plans["codex"], [])
        self.finish(plans["kimi"], [])
        work = self.store.claim(room_id, "claude")
        self.finish(work, [{"type": "complete", "task_id": "main", "result": "Concrete result"}])
        task = self.task(room_id, "main")
        with self.store._connection(write=True) as db:
            job_id = str(uuid4())
            db.execute("INSERT INTO jobs(id,room_id,provider,kind,status,text,error,created_at) VALUES(?,?,?,?,?,?,?,?)",
                       (job_id, room_id, "kimi", "team_review", "unknown", "Review", "native_turn_unconfirmed", self.now))
            db.execute("INSERT INTO team_jobs(job_id,room_id,run_id,phase,task_id,plan_revision,result_version,assignment_epoch) "
                       "VALUES(?,?,?,?,?,?,?,?)", (job_id, room_id, task["run_id"], "review", "main", 0,
                                                   task["result_version"], task["assignment_epoch"]))
        with self.store._connection() as db:
            choices, kind = self.store._team._review_choices(db, room_id, task, ["kimi", "codex", "claude"])
        self.assertEqual(kind, "independent_review")
        self.assertEqual(choices, ["codex", "kimi"], "Claude cannot review its own result; Codex goes before the failed reviewer")
        with self.store._connection() as db:
            probe, probe_kind = self.store._team._review_choices(db, room_id, {"owner": "claude", "dependencies_json": "[]"},
                ["kimi", "codex", "claude"], probe=True)
        self.assertEqual((probe, probe_kind), (["kimi", "codex"], "independent_review"),
                         "a review-capability probe keeps candidate order and never reads review history")
        with self.store._connection(write=True) as db:
            db.execute("INSERT INTO members(room_id,provider,name,status,adapter,bean_style) VALUES(?,?,?,'idle','claude','sprout')",
                       (room_id, "claude~x2", "Claude Code"))
        with self.store._connection() as db:
            choices, kind = self.store._team._review_choices(db, room_id, task, ["kimi", "claude"])
        self.assertEqual((choices, kind), (["claude~x2"], "clone_review"),
                         "a fresh owner session goes before the only already-failed peer")

    def test_planning_needs_no_coordination_call_at_all(self):
        # Catches any member being asked to confirm or coordinate once the author's list exists.
        room_id = self.room()
        author, peer = self.store.claim(room_id, "claude"), self.store.claim(room_id, "codex")
        self.finish(author, [proposal("main"), proposal("tests"),
                             {"type": "claim", "task_id": "main"}, {"type": "plan_ready"}])
        self.finish(peer, [])
        snapshot = self.store.snapshot(room_id)
        self.assertEqual(len(snapshot["jobs"]), 4)  # 2 planning + 2 independent work calls.
        self.assertEqual([(job["provider"], job["kind"]) for job in snapshot["jobs"] if job["status"] == "queued"],
                         [("claude", "team_work"), ("codex", "team_work")])
        self.assertFalse(any(job["kind"] == "team_coordinate" for job in snapshot["jobs"]))

    def test_user_supplement_is_idempotent_and_queues_busy_members_for_direct_answers(self):
        room_id = self.plan()
        before = len(self.store.snapshot(room_id)["jobs"])
        self.assertTrue(self.store.send_message(room_id, "Clarification while both tasks are queued", "all", "clarification"))
        self.assertFalse(self.store.send_message(room_id, "Clarification while both tasks are queued", "all", "clarification"))
        snapshot = self.store.snapshot(room_id)
        self.assertEqual(len(snapshot["jobs"]), before + 2)
        self.assertEqual(sum(job["kind"] == "team_user" and job["status"] == "queued" for job in snapshot["jobs"]), 2)
        self.assertEqual(sum(event["kind"] == "message" and event.get("text") == "Clarification while both tasks are queued" for event in snapshot["events"]), 1)

    def test_user_supplement_can_explicitly_resume_blocked_owned_task(self):
        room_id = self.plan(dependency=True)
        self.finish(self.store.claim(room_id, "claude"), [{"type": "block", "task_id": "main", "reason": "Need the missing requirement."}])
        self.assertTrue(self.store.send_message(room_id, "The requirement is now explicit.", "claude", "resume-message"))
        job = self.store.claim(room_id, "claude")
        self.assertEqual(job["kind"], "team_user")
        self.finish(job, [{"type": "claim", "task_id": "main"}])
        self.assertEqual(self.store.claim(room_id, "claude")["kind"], "team_work")

    def test_old_stored_call_budget_does_not_block_required_review(self):
        room_id = self.plan(dependency=True)
        job = self.store.claim(room_id, "claude")
        with self.store._connection(write=True) as db:
            db.execute("UPDATE rooms SET used=32,call_limit=32 WHERE id=?", (room_id,))
        self.finish(job, [{"type": "complete", "task_id": "main", "result": "Awaiting review"}])
        snapshot = self.store.snapshot(room_id)
        self.assertIsNone(snapshot["team"]["stop_reason"])
        self.assertNotEqual(snapshot["room"]["status"], "ready_for_user")
        self.assertIsNotNone(self.store.claim(room_id, "codex"))
        self.assertTrue(self.store.send_message(room_id, "Continue the authorized task", "claude", "after-old-budget"))

    def test_simple_results_can_progress_past_eight_calls_but_unchanged_peer_loop_stops_and_user_update_resets(self):
        self.store.close()
        self.store = RoomStore(self.path, clock=lambda: self.now,
                               agents={"claude": "Claude", "codex": "Codex", "helper": "Helper"})
        room_id, _ = self.store.create_room("Write a concrete answer", "claude", "simple-progress")
        self.store.send_message(room_id, "Produce an independent result", "helper", "independent-result")
        held = self.store.claim(room_id, "helper")
        provider = "claude"
        for index in range(12):
            job = self.store.claim(room_id, provider)
            self.assertIsNotNone(job)
            peer = "codex" if provider == "claude" else "claude"
            self.store.finish_job(job["id"], message=f"Concrete answer revision {index}",
                                  action={"to": peer, "kind": "help", "text": "Check the current answer"})
            provider = peer
        self.assertEqual(self.store.snapshot(room_id)["budget"]["used"], 13)
        for index in range(10):
            job = self.store.claim(room_id, provider)
            if job is None:
                break
            peer = "codex" if provider == "claude" else "claude"
            self.store.finish_job(job["id"], message="No new finding.",
                action={"to": peer, "kind": "help", "text": f"Reworded request {index}"})
            provider = peer
        in_flight = next(job for job in self.store.snapshot(room_id)["jobs"] if job["id"] == held["id"])
        self.assertEqual(in_flight["status"], "working")
        self.store.finish_job(held["id"], message="The independent result is complete.")
        blocked = self.store.snapshot(room_id)
        self.assertEqual(next(job for job in blocked["jobs"] if job["id"] == held["id"])["status"], "completed")
        self.assertTrue(any(event.get("job_id") == held["id"] and event.get("text") == "The independent result is complete." for event in blocked["events"]))
        self.assertEqual(blocked["room"]["status"], "needs_user")
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT blocked_reason FROM rooms WHERE id=?", (room_id,)).fetchone()[0], "no_progress")
        self.assertTrue(any(event.get("code") == "no_progress" for event in blocked["events"]))
        self.assertFalse(any(job["status"] in {"queued", "working"} for job in blocked["jobs"]))
        self.assertTrue(self.store.send_message(room_id, "New requirement: check this specific missing premise.", "claude", "simple-new-requirement"))
        fresh = self.store.claim(room_id, "claude")
        self.assertIsNotNone(fresh)
        self.store.finish_job(fresh["id"], message="No new finding.",
                              action={"to": "codex", "kind": "help", "text": "Check the new premise"})
        self.assertIsNotNone(self.store.claim(room_id, "codex"))

    def test_multiple_same_owner_tasks_are_serialized_and_paths_require_dependencies(self):
        room_id = self.room()
        author, peer = self.store.claim(room_id, "claude"), self.store.claim(room_id, "codex")
        self.finish(author, [proposal("one", paths=["main.py"]), proposal("two", dependencies=["one"], paths=["main.py"]),
                             {"type": "claim", "task_id": "one"}, {"type": "claim", "task_id": "two"}, {"type": "plan_ready"}])
        self.finish(peer, [])
        self.assertEqual(self.store.claim(room_id, "claude")["team"]["task_id"], "one")
        self.assertIsNone(self.store.claim(room_id, "claude"))
        self.assertIsNone(self.store.claim(room_id, "codex"))

    def test_review_queue_is_not_duplicated_across_three_independent_members(self):
        self.store.close()
        self.store = RoomStore(self.path, clock=lambda: self.now, agents={"claude": "Claude", "codex": "Codex", "helper": "Helper"})
        room_id = self.room()
        plans = {provider: self.store.claim(room_id, provider) for provider in ("claude", "codex", "helper")}
        self.finish(plans["claude"], [proposal("one"), {"type": "claim", "task_id": "one"}, {"type": "plan_ready"}])
        for provider in ("codex", "helper"):
            self.finish(plans[provider], [])
        work = self.store.claim(room_id, "claude")
        self.finish(work, [{"type": "complete", "task_id": "one", "result": "Result"}])
        for _ in range(3):
            self.store.reconcile_team(room_id)
        snapshot = self.store.snapshot(room_id)
        self.assertEqual(sum(job["kind"] == "team_review" for job in snapshot["jobs"]), 1)

    def test_team_sandbox_execution_records_observation_without_legacy_feedback(self):
        room_id = self.store.create_room("Sandbox goal", "claude", "sandbox-team", collaboration=True, mode="python_sandbox")[0]
        # This fixture starts at the accepted task boundary; runner integration
        # and cleanup are owned by service tests, not fabricated by this test.
        with self.store._connection(write=True) as db:
            db.execute("UPDATE jobs SET status='completed' WHERE room_id=?", (room_id,))
            db.execute("UPDATE teams SET phase='ready_for_user' WHERE room_id=?", (room_id,))
            db.execute("UPDATE rooms SET status='ready_for_user' WHERE id=?", (room_id,))
        reservation = self.store.reserve_execution(room_id, 1, "a" * 64)
        self.assertIsNotNone(reservation)
        self.assertTrue(self.store.claim_execution(reservation["id"]))
        self.store.finish_execution(reservation["id"], {"cleanup_confirmed": True, "status": "completed", "exit_code": 0})
        snapshot = self.store.snapshot(room_id)
        self.assertEqual(snapshot["room"]["status"], "ready_for_user")
        self.assertFalse(any(job["kind"] == "execution" for job in snapshot["jobs"]))
        second = self.store.reserve_execution(room_id, 2, "b" * 64)
        self.store.claim_execution(second["id"])
        self.store.finish_execution(second["id"], {"cleanup_confirmed": True, "status": "completed", "exit_code": 1})
        snapshot = self.store.snapshot(room_id)
        self.assertEqual(snapshot["team"]["stop_reason"], "execution_failed")
        self.assertEqual(snapshot["room"]["status"], "needs_user")

    def test_unavailable_task_capability_never_starts_work(self):
        # Catches: a task needing a capability no partner has being recorded (it was stored blocked
        # from birth and held the plan in planning for good) or, worse, dispatched as work.
        room_id = self.room()
        author = self.store.claim(room_id, "claude")
        self.assertCode("team_capability_unavailable", lambda: self.store.prevalidate_team_result(
            author["id"], [proposal("art", capability="image"), {"type": "plan_ready"}]))
        snapshot = self.store.snapshot(room_id)
        self.assertEqual(snapshot["team"]["tasks"], [])
        self.assertFalse(any(job["kind"] == "team_work" for job in snapshot["jobs"]))


if __name__ == "__main__":
    unittest.main()
