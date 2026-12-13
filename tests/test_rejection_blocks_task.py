"""A refused reply, or a call that keeps failing, holds back only its own task.

While another partner is still at work, a reply the host refuses for a reason
no format correction fixes, or a task whose call failed as often as the host
retries it in place, blocks that one task. The other calls go on; once nothing
else can run, the host reopens the task by itself. A refusal that left changes
outside the task still stops the room, as do the stops kept for data safety.

Fictional project, real SQLite and the real job loop; only the native transport
is synthetic (see test_task_pool).
"""
import asyncio
import hashlib
from unittest.mock import patch

from local_agent_coordinator import room_service
from local_agent_coordinator.room_service import RoomError
import test_confined_call_failure as confined
import test_task_pool as pool

plan = pool.plan


class RejectionBlocksTask(confined.ConfinedCallFailure):
    # Only the cases below; the confined cases run in their own module.
    locals().update({name: None for name in dir(confined.ConfinedCallFailure) if name.startswith("test_")})

    def refuse(self, task_id, code, *, before=None):
        """Refuse the first work reply for task_id with code, as the host's own checks would."""
        original, refused = self.service._validate_team_result, []

        def validate(job, parsed):
            team = job.get("team") or {}
            if team.get("job_phase") == "work" and team.get("task_id") == task_id and not refused:
                refused.append(job["id"])
                if before is not None:
                    before(job)
                raise RoomError(code)
            return original(job, parsed)
        patcher = patch.object(self.service, "_validate_team_result", side_effect=validate)
        patcher.start()
        self.addCleanup(patcher.stop)
        return refused

    def until_blocked(self, task_id):
        async def condition():
            return (await self.statuses()).get(task_id) == "blocked"
        return condition

    async def continue_by_host(self):
        """Let the host's own continue fire until the room is done (no real waiting)."""
        with patch.object(room_service, "_auto_continue_delay", lambda attempts: 0), \
                patch.object(room_service, "_AUTO_CONTINUE_RETRY_SECONDS", 0):
            for _ in range(20):
                await self.service.expire_tasks()
                state = self.service._auto_continues.get(self.room_id)
                if state and state["task"] is not None:
                    await state["task"]
                await self.settle()
                if (await self.state())["objective"]["status"] == "complete":
                    break
        return await self.state()

    async def test_a_refused_reply_blocks_only_its_task_and_the_other_partner_finishes(self):
        # Catches the whole room stopping on a refusal no correction fixes (team_scope_conflict here):
        # the other partner's call was cut off as invoke_interrupted and a new run started.
        self.plan = [plan("T1"), plan("T2")]
        refused = self.refuse("T1", "team_scope_conflict")
        self.holds["T2"] = self.until_blocked("T1")
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual(len(refused), 1)
        self.assertEqual(self.kinds(state, "objective_stopped"), [])
        t1 = next(task for task in state["team"]["tasks"] if task["id"] == "T1")
        self.assertEqual((t1["status"], t1["blocked_reason"], t1["block_cause"]), ("blocked", "team_scope_conflict", None))
        self.assertEqual(self.work_jobs(state, "T2"), [("completed", None)], "the other call was not cut off")
        self.assertEqual([job["error"] for job in state["jobs"] if job["error"]], ["team_scope_conflict"])
        self.assertEqual((state["objective"]["status"], state["stop_kind"]), ("needs_user", "auto"))
        final = await self.continue_by_host()
        self.assertEqual(final["objective"]["status"], "complete", final["team"])
        self.assertEqual(self.work_jobs(final, "T1"), [("failed", "team_scope_conflict"), ("completed", None)])
        self.assertEqual(final["current_run"]["number"], 1, "no new run was started")

    async def test_a_partner_whose_task_is_held_back_does_not_read_as_waiting_for_the_user(self):
        # Catches the held-back partner being marked needs_user: the room read as waiting for the user while
        # the other partner was still at work, though only the host's own continue was needed for the task.
        self.plan = [plan("T1"), plan("T2")]
        self.refuse("T1", "team_scope_conflict")
        seen = {}

        async def look_once_t1_is_blocked():
            state = await self.state()
            if {task["id"]: task["status"] for task in state["team"]["tasks"]}.get("T1") != "blocked":
                return False
            seen.update(members={member["id"]: member["status"] for member in state["members"]}, room=state["room"]["status"])
            return True
        self.holds["T2"] = look_once_t1_is_blocked
        await self.create(["claude", "codex"])
        await self.settle()
        self.assertEqual(seen, {"members": {"claude": "idle", "codex": "working"}, "room": "running"})
        final = await self.continue_by_host()
        self.assertEqual(final["objective"]["status"], "complete", final["team"])
        self.assertEqual(self.workers()["T1"], "claude", "the held-back task stayed its owner's")

    async def test_a_partner_whose_task_is_held_back_takes_other_ready_work(self):
        # Catches the opposite mistake: the held-back partner sitting idle while ready work waits.
        self.plan = [plan("T1"), plan("T2"), plan("T3")]
        self.refuse("T1", "team_scope_conflict")
        self.holds["T2"] = self.started("T3", 1)
        await self.create(["claude", "codex"])
        await self.settle()
        self.assertEqual(sorted(self.works[:2]), [("claude", "T1"), ("codex", "T2")])  # side by side, in either order
        self.assertEqual(self.works[2], ("claude", "T3"))
        final = await self.continue_by_host()
        self.assertEqual(final["objective"]["status"], "complete", final["team"])
        self.assertEqual({task["id"]: task["owner"] for task in final["team"]["tasks"]}, {"T1": "claude", "T2": "codex", "T3": "claude"})

    async def test_a_held_back_partner_is_not_given_a_task_on_the_files_its_held_task_lists(self):
        # Catches the held-back partner taking another task on the same file from its own private copy, which
        # still holds the refused task's unpublished edits: they landed with the other task's result, unreviewed.
        self.plan = [plan("T1"), plan("T2"), plan("T3", paths=["T1.py"])]
        self.refuse("T1", "team_scope_conflict")
        self.holds["T2"] = self.until_blocked("T1")
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual(sorted(self.works[:2]), [("claude", "T1"), ("codex", "T2")])  # side by side, in either order
        self.assertEqual(self.works[2], ("codex", "T3"))
        t3 = next(task for task in state["team"]["tasks"] if task["id"] == "T3")
        self.assertEqual((t3["owner"], t3["status"]), ("codex", "accepted"))
        shared = self.service.store.native_workspace(self.room_id, "codex")
        self.assertEqual((pool.Path(shared["project"]) / "T1.py").read_text(), "# T3 by codex\n")
        # T1 goes back to claude and meets T3's result through the merge, not inside it. (This fake
        # partner rewrites the whole file, so the two meet on the same line.) Its unpublished edit
        # meets T3's result as the call starts: claude's copy holds both between git's markers.
        await self.continue_by_host()
        self.assertEqual(self.works[3], ("claude", "T1"))
        resumed = [call["context"] for call in self.fake.calls if call["context"]["self"] == "claude"
                   and call["context"]["job"]["job_phase"] == "work" and (call["context"]["task"] or {}).get("id") == "T1"][-1]
        self.assertEqual([(item["path"], item.get("markers")) for item in resumed["native_workspace"]["conflicts"]],
                         [("T1.py", True)])

    async def test_a_held_file_meets_a_newer_shared_copy_through_the_merge_and_the_host_records_it(self):
        # T1's refused edits are kept while codex's T3 lands on the same file, and claude's next call
        # (T3's review: nobody else can) starts from it. Catches the kept file being frozen there: it then
        # matched neither T3's result nor the host's record and the room stopped
        # (native_recovery_unpublished_changes). It is merged instead; both wrote the whole file, so git's
        # markers hold both sides, claude's own bytes stay whole under yours_path, and the host's record
        # follows what it wrote. (test_held_work_review covers who reviews and the merge in full.)
        self.plan = [plan("T1"), plan("T2"), plan("T3", paths=["T1.py"])]
        original = self.service._validate_team_result

        def validate(job, parsed):
            team = job.get("team") or {}
            if team.get("job_phase") == "work" and team.get("task_id") == "T1":
                raise RoomError("invalid_team_task")
            return original(job, parsed)
        patcher = patch.object(self.service, "_validate_team_result", side_effect=validate)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.holds["T2"] = self.until_blocked("T1")
        await self.create(["claude", "codex"])
        await self.settle()
        self.assertEqual(sorted(self.works[:3]), [("claude", "T1"), ("claude", "T1"), ("codex", "T2")])  # in either order
        self.assertEqual(self.works[3:], [("codex", "T3")])
        state = await self.state()
        self.assertEqual(self.kinds(state, "objective_stopped"), [], state["team"])
        self.assertEqual({task["id"]: task["status"] for task in state["team"]["tasks"]},
                         {"T1": "blocked", "T2": "accepted", "T3": "accepted"})
        self.assertEqual(self.service._project(self.room_id).files_for_paths(["T1.py"])[0]["content"], "# T3 by codex\n")
        workspace = self.service.store.native_workspace(self.room_id, "claude")
        private = (pool.Path(workspace["project"]) / "T1.py").read_bytes()
        self.assertEqual(private, b"<<<<<<< your private copy\n# T1 by claude\n=======\n"
                                  b"# T3 by codex\n>>>>>>> shared copy (merged first)\n")
        self.assertEqual([(item["path"], item.get("markers")) for item in workspace["conflicts"]], [("T1.py", True)])
        self.assertEqual(pool.Path(workspace["conflicts"][0]["yours_path"]).read_text(), "# T1 by claude\n")
        kept = self.service.store.partner_retained_files(self.room_id, "claude")
        self.assertEqual(list(kept), ["T1.py"])
        self.assertEqual(kept["T1.py"]["sha256"], hashlib.sha256(private).hexdigest())

    async def test_a_refused_reply_that_changed_files_outside_its_task_still_stops_the_room(self):
        # Catches the narrower block reaching a call whose effects reach past its own task.
        self.plan = [plan("T1"), plan("T2")]

        def stray(job):
            state = self.service.store.native_workspace(job["room_id"], job["provider"])
            (pool.Path(state["project"]) / "stray.txt").write_text("Written outside the task.\n")
        self.refuse("T1", "team_scope_conflict", before=stray)
        self.holds["T2"] = self.never
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual(state["team"]["stop_reason"], "team_scope_conflict")
        self.assertIn(("team_scope_conflict",), [(event["code"],) for event in self.kinds(state, "objective_stopped")])
        self.assertIn("invoke_interrupted", [job["error"] for job in state["jobs"]])

    async def test_a_task_whose_call_keeps_failing_is_blocked_not_the_room(self):
        # Catches the third confined failure stopping everyone: only that task waits; the other
        # partner's call runs to its end.
        self.plan = [plan("T1"), plan("T2")]
        self.fail_calls("work", "T1", times=3)
        self.holds["T2"] = self.until_blocked("T1")
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual([event["attempt"] for event in self.kinds(state, "call_failure_confined")], [1, 2])
        self.assertEqual(self.kinds(state, "objective_stopped"), [])
        t1 = next(task for task in state["team"]["tasks"] if task["id"] == "T1")
        self.assertEqual((t1["status"], t1["blocked_reason"], t1["block_cause"]), ("blocked", "cli_nonzero_exit", None))
        self.assertEqual(self.work_jobs(state, "T1"), [("failed", "cli_nonzero_exit")] * 3)
        self.assertEqual(self.work_jobs(state, "T2"), [("completed", None)])
        final = await self.continue_by_host()
        self.assertEqual(final["objective"]["status"], "complete", final["team"])


if __name__ == "__main__":
    import unittest
    unittest.main()
