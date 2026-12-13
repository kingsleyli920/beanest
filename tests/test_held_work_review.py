"""A partner whose held-back task keeps edits in its private copy, and a result on the same file.

The host holds back claude's T1 (its reply was refused twice) and keeps T1's
unpublished edit of app.py in claude's private copy. codex's T3 then changes
app.py too. Another partner reviews T3 when there is one, else another session
of claude's; only when neither exists does claude review it itself, and then
its kept edit is merged with T3's result as git merges: changes at different
places both stay, changes to the same lines stay between git's markers until
T1 comes back to claude. Before, claude's review found its kept file differing
from what the host had recorded and the room stopped with
native_recovery_unpublished_changes.

Fictional project, real SQLite, real private git trees and the real job loop;
only the native transport is synthetic (see test_task_pool).
"""
import asyncio
import hashlib
from pathlib import Path
from unittest.mock import patch

from local_agent_coordinator.room_service import RoomError
import test_rejection_blocks_task as rejection
import test_task_pool as pool

plan = pool.plan

APP = "def alpha():\n    return 1\n\n\ndef middle():\n    return 0\n\n\ndef beta():\n    return 2\n"
T1_EDIT = APP.replace("    return 1\n", "    return 10\n")
T3_RESULT = APP.replace("    return 2\n", "    return 20\n")
BOTH = T1_EDIT.replace("    return 2\n", "    return 20\n")


class HeldWorkReview(rejection.RejectionBlocksTask):
    # Only the cases below; the rejection cases run in their own module.
    locals().update({name: None for name in dir(rejection.RejectionBlocksTask) if name.startswith("test_")})

    async def asyncSetUp(self):
        await super().asyncSetUp()
        source = self.root / "app-source"
        source.mkdir()
        (source / "app.py").write_text(APP)
        self.registration = await self.service.register_project("App", str(source), selection_kind="folder")
        # What each work call makes of app.py, from the text it finds there.
        self.edits = {"T1": lambda text: text.replace("    return 1\n", "    return 10\n"),
                      "T3": lambda text: text.replace("    return 2\n", "    return 20\n")}
        self.reviewed = {}    # task id -> (private tree, app.py text, conflicts) the review call found
        self.resumed = []     # (app.py text, conflicts) each T1 call after the hold found
        self.refused = []
        original = self.service._validate_team_result

        def validate(job, parsed):
            # T1's reply is refused twice (once more after the format correction), so the host holds it back.
            team = job.get("team") or {}
            if team.get("job_phase") == "work" and team.get("task_id") == "T1" and len(self.refused) < 2:
                self.refused.append(job["id"])
                raise RoomError("invalid_team_task")
            return original(job, parsed)
        patcher = patch.object(self.service, "_validate_team_result", side_effect=validate)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def handler(self, agent, context, cwd):
        member, phase, task = context["self"], context["job"]["job_phase"], context["task"]
        if phase == "work" and "app.py" in task["write_paths"]:
            self.works.append((member, task["id"]))
            hold = self.holds.get(task["id"])
            for _ in range(500):
                if hold is None or await hold():
                    break
                await asyncio.sleep(0.01)
            text = (cwd / "app.py").read_text()
            if task["id"] == "T1" and len(self.refused) >= 2:
                self.resumed.append((text, (context.get("native_workspace") or {}).get("conflicts")))
            (cwd / "app.py").write_text(self.edits[task["id"]](text))
            return pool.native_reply(context, [{"type": "complete", "task_id": task["id"], "result": "Changed app.py."}])
        if phase == "review" and task["id"] == "T3":
            self.reviewed["T3"] = (cwd, (cwd / "app.py").read_text(), (context.get("native_workspace") or {}).get("conflicts"))
        return await super().handler(agent, context, cwd)

    def board(self):
        # T3 starts only once T1 is held back: T2 waits for that, and T3 follows T2.
        self.plan = [plan("T1", paths=["app.py"]), plan("T2"), plan("T3", paths=["app.py"], dependencies=["T2"])]
        self.holds["T2"] = self.until_blocked("T1")

    def raw(self, sql):
        with self.service.store._connection() as db:
            return [tuple(row) for row in db.execute(sql, (self.room_id,))]

    def private(self, member):
        return Path(self.service.store.native_workspace(self.room_id, member)["project"])

    def shared_app(self):
        return self.service._project(self.room_id).files_for_paths(["app.py"])[0]["content"]

    async def held_and_t3_accepted(self):
        await self.settle()
        state = await self.state()
        self.assertEqual(self.kinds(state, "objective_stopped"), [], state["team"])
        self.assertEqual([job["error"] for job in state["jobs"] if job["error"]], ["invalid_team_task"] * 2)
        self.assertEqual({task["id"]: (task["status"], task["owner"]) for task in state["team"]["tasks"]},
                         {"T1": ("blocked", "claude"), "T2": ("accepted", "codex"), "T3": ("accepted", "codex")})
        self.assertEqual(self.shared_app(), T3_RESULT)
        return state

    async def test_another_partner_reviews_a_result_on_a_file_the_held_partner_keeps_an_edit_in(self):
        # Catches the held partner being picked by the usual fair order although third was free to
        # review: its review found its kept file changed and the room stopped.
        self.board()
        await self.create(["claude", "codex", "third"], members={"third": {"role": {"id": "reviewer"}}})
        state = await self.held_and_t3_accepted()
        self.assertEqual(self.raw("SELECT reviewer FROM shared_tasks WHERE room_id=? AND id='T3'"), [("third",)])
        self.assertEqual(self.reviewed["T3"][1], T3_RESULT, "the reviewer read the result alone")
        self.assertEqual((self.private("claude") / "app.py").read_text(), T1_EDIT, "claude's kept edit is untouched")
        self.assertEqual(self.kinds(state, "held_work_merged"), [])

    async def test_another_session_of_the_held_partner_reviews_when_no_other_partner_can(self):
        # Catches claude's own session reviewing although it may open another one, whose private
        # copy holds nothing of T1: the result would be read mixed with T1's kept edit.
        self.service.store.parallel_limits = lambda: {"claude": 2}
        self.board()
        await self.create(["claude", "codex"])
        state = await self.held_and_t3_accepted()
        self.assertEqual(self.raw("SELECT reviewer FROM shared_tasks WHERE room_id=? AND id='T3'"), [("claude~x2",)])
        tree, text, conflicts = self.reviewed["T3"]
        self.assertNotEqual(tree, self.private("claude"), "a private copy of its own")
        self.assertEqual((text, conflicts), (T3_RESULT, []))
        self.assertEqual((self.private("claude") / "app.py").read_text(), T1_EDIT, "claude's kept edit is untouched")
        self.assertEqual(self.kinds(state, "held_work_merged"), [])

    async def test_the_held_partner_reviews_with_its_kept_edit_merged_when_nobody_else_can(self):
        # The reported case: only claude can review T3. Catches the room stopping on
        # native_recovery_unpublished_changes, and T1's kept edit being lost on the way.
        self.board()
        await self.create(["claude", "codex"])
        state = await self.held_and_t3_accepted()
        self.assertEqual(self.raw("SELECT reviewer FROM shared_tasks WHERE room_id=? AND id='T3'"), [("claude",)])
        self.assertEqual(self.reviewed["T3"][1:], (BOTH, []), "the result merged with T1's kept edit, as git merges")
        self.assertEqual([(event["task_id"], [file["path"] for file in event["observation"]["files"]])
                          for event in self.kinds(state, "held_work_merged")], [("T1", ["app.py"])])
        kept = self.service.store.partner_retained_files(self.room_id, "claude")
        self.assertEqual(kept["app.py"]["sha256"], hashlib.sha256(BOTH.encode()).hexdigest(),
                         "the host recorded the merged bytes it wrote")
        self.assertEqual(state["objective"]["status"], "needs_user")
        final = await self.continue_by_host()
        self.assertEqual(final["objective"]["status"], "complete", final["team"])
        self.assertEqual(self.resumed, [(BOTH, [])])
        self.assertEqual(self.shared_app(), BOTH, "both changes landed")

    async def test_a_conflict_between_the_kept_edit_and_the_result_goes_back_with_the_held_task(self):
        # Catches the room stopping, or claude's kept edit being dropped for T3's, when both change the
        # same line: the review goes on, and T1 comes back to claude with both sides between git's markers.
        self.edits["T3"] = lambda text: text.replace("    return 1\n", "    return 11\n")
        self.board()
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual(self.kinds(state, "objective_stopped"), [], state["team"])
        self.assertEqual({task["id"]: task["status"] for task in state["team"]["tasks"]},
                         {"T1": "blocked", "T2": "accepted", "T3": "accepted"})
        _, text, conflicts = self.reviewed["T3"]
        self.assertIn("<<<<<<< your private copy\n    return 10\n", text)
        self.assertIn("    return 11\n>>>>>>> shared copy (merged first)\n", text)
        self.assertEqual([(item["path"], item.get("markers")) for item in conflicts], [("app.py", True)])
        self.assertEqual(Path(conflicts[0]["yours_path"]).read_text(), T1_EDIT, "claude's kept edit is kept whole")
        # T1 comes back with the conflict; claude settles it and the room finishes.
        self.edits["T1"] = lambda text: APP.replace("    return 1\n", "    return 21\n")
        final = await self.continue_by_host()
        self.assertEqual(final["objective"]["status"], "complete", final["team"])
        self.assertEqual(len(self.resumed), 1)
        self.assertEqual(self.resumed[0][0], text)
        self.assertEqual([(item["path"], item.get("markers")) for item in self.resumed[0][1]], [("app.py", True)])
        self.assertEqual(self.shared_app(), APP.replace("    return 1\n", "    return 21\n"))

    async def test_a_held_partners_next_task_on_other_files_meets_the_result_on_its_kept_file(self):
        # Catches the same stop one call later: third (a reviewer only) reviews T3, then claude takes T5,
        # whose call starts from a shared copy where T3 changed the file T1 keeps an edit in.
        self.plan = [plan("T1", paths=["app.py"]), plan("T2"), plan("T3", paths=["app.py"], dependencies=["T2"]),
                     plan("T4", dependencies=["T3"]), plan("T5", dependencies=["T3"])]
        self.holds["T2"] = self.until_blocked("T1")
        await self.create(["claude", "codex", "third"], members={"third": {"role": {"id": "reviewer"}}})
        await self.settle()
        state = await self.state()
        self.assertEqual(self.kinds(state, "objective_stopped"), [], state["team"])
        self.assertIn(("claude", "T5"), self.works)
        self.assertEqual({task["id"]: task["status"] for task in state["team"]["tasks"]},
                         {"T1": "blocked", "T2": "accepted", "T3": "accepted", "T4": "accepted", "T5": "accepted"})
        self.assertEqual((self.private("claude") / "app.py").read_text(), BOTH)
        final = await self.continue_by_host()
        self.assertEqual(final["objective"]["status"], "complete", final["team"])
        self.assertEqual(self.shared_app(), BOTH, "both changes landed")


if __name__ == "__main__":
    import unittest
    unittest.main()
