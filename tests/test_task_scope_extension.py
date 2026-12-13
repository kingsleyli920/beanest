"""A partner working a task takes files no unfinished task holds into it and keeps working.

Fictional projects and partner mixes. The store tests use real SQLite; the
service tests drive the real job loop and private native trees with only the
native transport synthetic.
"""
import asyncio
import hashlib
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from local_agent_coordinator.room_store import RoomError, RoomStore
from tests import test_native_room_service as native
from test_team_store import proposal
from fixtures.retired_nonwork_host import work_after_every_planner

native_reply = native.native_reply


def extend(task_id, paths):
    return {"type": "extend", "task_id": task_id, "write_paths": list(paths)}


def complete(task_id):
    return {"type": "complete", "task_id": task_id, "result": "Delivered with the extra file."}


class ScopeExtensionStore(unittest.TestCase):
    """T0 (codex, base.py) and T1 (claude, a.py) run now; T2 (kimi, b.py) waits on T0."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = RoomStore(Path(self.directory.name) / "rooms.sqlite3", clock=lambda: 1000.0,
                               agents={"claude": "Claude", "codex": "Codex", "kimi": "Kimi"})
        native.planned_owners(self.store)  # planned owners stay put
        self.room_id = self.store.create_room("Ship the ledger tool", "claude", str(uuid4()), collaboration=True)[0]
        plans = {provider: self.store.claim(self.room_id, provider) for provider in ("claude", "codex", "kimi")}
        self.finish(plans["claude"], [proposal("T0", paths=["base.py"]), proposal("T1", paths=["a.py"]),
                                      proposal("T2", dependencies=["T0"], paths=["b.py"]),
                                      {"type": "claim", "task_id": "T1"}, {"type": "plan_ready"}])
        self.finish(plans["codex"], [{"type": "claim", "task_id": "T0"}, {"type": "plan_ready"}])
        self.finish(plans["kimi"], [{"type": "claim", "task_id": "T2"}, {"type": "plan_ready"}])
        for _ in range(6):
            if self.store.snapshot(self.room_id)["team"]["phase"] == "working":
                break
            for provider in ("claude", "codex", "kimi"):
                job = self.store.claim(self.room_id, provider)
                if job and job["kind"] in {"team_coordinate", "team_plan"}:
                    self.finish(job, [{"type": "plan_ready"}])
        self.t1_work = self.store.claim(self.room_id, "claude")
        self.t0_work = self.store.claim(self.room_id, "codex")
        self.assertEqual((self.t1_work["team"]["task_id"], self.t0_work["team"]["task_id"]), ("T1", "T0"))

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def tasks(self):
        return {task["id"]: task for task in self.store.snapshot(self.room_id)["team"]["tasks"]}

    def events(self, kind):
        return [event for event in self.store.snapshot(self.room_id)["events"] if event["kind"] == kind]

    def finish(self, job, commands):
        self.assertTrue(self.store.prevalidate_team_result(job["id"], commands))
        self.store.finish_job(job["id"], message="Concrete response", team_commands=commands)

    def refused(self, job, commands, code):
        before = self.tasks()
        with self.assertRaises(RoomError) as error:
            self.store.prevalidate_team_result(job["id"], commands)
        self.assertEqual(error.exception.code, code)
        self.assertEqual(self.tasks(), before, "a refused reply changes nothing")

    def accept_t0(self):
        self.finish(self.t0_work, [complete("T0")])
        review = self.store.claim(self.room_id, "kimi")
        self.assertEqual((review["team"]["job_phase"], review["team"]["task_id"]), ("review", "T0"))
        self.finish(review, [{"type": "review", "task_id": "T0", "verdict": "accept", "reason": "Read the result."}])
        self.assertEqual(self.tasks()["T0"]["status"], "accepted")

    def test_the_owner_takes_a_file_no_task_holds_and_keeps_working(self):
        # Catches the old dead end: a needed file outside the task forced a stop and a replan.
        self.finish(self.t1_work, [extend("T1", ["shared/util.py"]), complete("T1")])
        task = self.tasks()["T1"]
        self.assertEqual((task["status"], task["write_paths"], task["dependencies"]), ("review", ["a.py", "shared/util.py"], []))
        [event] = self.events("task_scope_extended")
        self.assertEqual({key: event.get(key) for key in ("sender", "task_id", "paths", "taken_from", "dependencies_added")},
                         {"sender": "claude", "task_id": "T1", "paths": ["shared/util.py"], "taken_from": None,
                          "dependencies_added": None})
        self.assertEqual(self.store.snapshot(self.room_id)["team"]["phase"], "working")
        self.assertEqual([event for event in self.store.snapshot(self.room_id)["events"]
                          if event["kind"].startswith("internal_replan")], [])

    def test_a_folder_another_task_lists_is_added_and_stays_with_that_task_too(self):
        # Catches a folder entry in another task still refusing an extend (team_extend_path_held).
        with self.store._connection(write=True) as db:  # Fixture: the unfinished T2 lists a folder.
            db.execute("UPDATE shared_tasks SET write_paths_json=? WHERE room_id=? AND id='T2'", ('["b.py", "shared"]', self.room_id))
        self.finish(self.t1_work, [extend("T1", ["shared", "shared/probe/util.py"]), complete("T1")])
        self.assertEqual(self.tasks()["T1"]["write_paths"], ["a.py", "shared", "shared/probe/util.py"])
        self.assertEqual(self.tasks()["T2"]["write_paths"], ["b.py", "shared"])

    def test_a_file_the_same_partners_other_unfinished_task_lists_is_added_and_stays_there_too(self):
        # Catches extend moving a path out of another task: write_paths only show who is changing
        # what, so both tasks keep listing the file.
        with self.store._connection(write=True) as db:  # Fixture: the waiting T2 belongs to claude too.
            db.execute("UPDATE shared_tasks SET owner='claude',write_paths_json=? WHERE room_id=? AND id='T2'",
                       ('["b.py", "keep.py"]', self.room_id))
        self.finish(self.t1_work, [extend("T1", ["b.py"]), complete("T1")])
        self.assertEqual(self.tasks()["T1"]["write_paths"], ["a.py", "b.py"])
        self.assertEqual(self.tasks()["T2"]["write_paths"], ["b.py", "keep.py"])
        [event] = self.events("task_scope_extended")
        self.assertEqual((event["paths"], event.get("moved_from_own_tasks")), (["b.py"], None))

    def test_a_file_a_task_nobody_has_taken_lists_is_added_and_that_task_keeps_it(self):
        # Catches a partner having to throw away a fix, or stop the round for a replan, because the
        # file sits in a task nobody has started (2026-12-07, a nameplate fix that also had to
        # correct an editor config listed by a batch five tasks later); nothing moves either.
        with self.store._connection(write=True) as db:  # Fixture: T2 is still in the pool, untaken.
            db.execute("UPDATE shared_tasks SET owner=NULL,status='open',write_paths_json=? WHERE room_id=? AND id='T2'",
                       ('["b.py", "keep.py"]', self.room_id))
        self.finish(self.t1_work, [extend("T1", ["b.py"]), complete("T1")])
        self.assertEqual(self.tasks()["T1"]["write_paths"], ["a.py", "b.py"])
        self.assertEqual(self.tasks()["T2"]["write_paths"], ["b.py", "keep.py"])
        [event] = self.events("task_scope_extended")
        self.assertEqual((event["paths"], event.get("moved_from_untaken_tasks")), (["b.py"], None))

    def test_a_file_an_ownerless_task_already_delivered_in_is_added_too(self):
        # Catches a task handed back to the pool after delivering still refusing an extend: its
        # work in the file is in the shared copy, and a later result is merged on top of it.
        with self.store._connection(write=True) as db:  # Fixture: T2 delivered once, then went back to the pool.
            db.execute("UPDATE shared_tasks SET owner=NULL,status='open',result_version=1 WHERE room_id=? AND id='T2'",
                       (self.room_id,))
        self.finish(self.t1_work, [extend("T1", ["b.py"]), complete("T1")])
        self.assertEqual((self.tasks()["T1"]["write_paths"], self.tasks()["T2"]["write_paths"]), (["a.py", "b.py"], ["b.py"]))

    def test_files_unfinished_tasks_list_are_added_whole_without_waiting(self):
        # Catches two open tasks listing one file being refused (team_extend_path_held), or extend
        # ordering the tasks: neither waits for the other.
        self.finish(self.t0_work, [complete("T0")])
        self.assertEqual(self.tasks()["T0"]["status"], "review")  # A task under review has not finished.
        self.finish(self.t1_work, [extend("T1", ["b.py", "shared/util.py", "base.py"]), complete("T1")])
        tasks = self.tasks()
        self.assertEqual((tasks["T1"]["write_paths"], tasks["T1"]["dependencies"]),
                         (["a.py", "b.py", "shared/util.py", "base.py"], []))
        self.assertEqual((tasks["T2"]["write_paths"], tasks["T0"]["write_paths"]), (["b.py"], ["base.py"]))
        [event] = self.events("task_scope_extended")
        self.assertEqual(event["paths"], ["b.py", "shared/util.py", "base.py"])

    def test_a_finished_tasks_file_is_added_without_an_order_between_the_two(self):
        # Catches extend still adding a dependency on the task that wrote the file before: results
        # changing one file are merged, so nothing has to run after anything for that.
        self.accept_t0()
        self.finish(self.t1_work, [extend("T1", ["base.py"]), complete("T1")])
        task = self.tasks()["T1"]
        self.assertEqual((task["write_paths"], task["dependencies"]), (["a.py", "base.py"], []))
        [event] = self.events("task_scope_extended")
        self.assertEqual((event.get("taken_from"), event.get("dependencies_added")), (None, None))
        later = self.store.claim(self.room_id, "kimi")
        self.assertEqual(later["team"]["task_id"], "T2")
        self.assertTrue(self.store.prevalidate_team_result(later["id"], [complete("T2")]))

    def test_only_the_owners_own_work_call_may_extend(self):
        # Catches a peer, a reviewer or a user reply widening a task it does not work on.
        self.refused(self.t0_work, [extend("T1", ["x.py"]), complete("T0")], "team_task_permission")
        self.finish(self.t0_work, [complete("T0")])
        review = self.store.claim(self.room_id, "kimi")
        self.assertEqual(review["team"]["job_phase"], "review")
        self.refused(review, [extend("T0", ["x.py"]),
                              {"type": "review", "task_id": "T0", "verdict": "accept", "reason": "Read it."}], "team_task_permission")
        self.assertTrue(self.store.send_message(self.room_id, "Please also touch x.py.", "codex", str(uuid4())))
        reply = self.store.claim(self.room_id, "codex")
        self.assertEqual(reply["kind"], "team_user")
        self.refused(reply, [extend("T0", ["x.py"])], "team_task_permission")


class ScopeExtensionService(unittest.IsolatedAsyncioTestCase):
    """A fictional two-file project; claude works T1 (main.py), codex works T2 (notes.md) after it."""
    create = native.NativeRoomServiceTests.create
    settle = native.NativeRoomServiceTests.settle
    asyncTearDown = native.NativeRoomServiceTests.asyncTearDown

    async def asyncSetUp(self):
        await native.NativeRoomServiceTests.asyncSetUp(self)
        # codex claims T2 while planning; its call waits for the author's list so the claim can name T2.
        native.planned_owners(self.service, after_the_author=True)
        self.fake.handler = self.handler
        self.plan = [("T1", "claude", ["main.py"], []), ("T2", "codex", ["notes.md"], ["T1"])]
        self.work = {}

    def handler(self, agent, context, cwd):
        phase, board, task = context["job"]["job_phase"], context["team"], context["task"]
        if phase in {"plan", "coordinate"}:
            commands = []
            if not board["tasks"] and context["self"] == board["plan_author"]:
                for task_id, owner, paths, dependencies in self.plan:
                    commands.append(native.proposal(task_id, paths=paths, capability="python", dependencies=dependencies))
                    if owner == context["self"]:
                        commands.append({"type": "claim", "task_id": task_id})
            for item in board["tasks"]:
                planned = next((value for value in self.plan if value[0] == item["id"]), None)
                if planned and planned[1] == context["self"] and item["owner"] is None:
                    commands.append({"type": "claim", "task_id": item["id"]})
            if board["tasks"] or commands:
                commands.append({"type": "plan_ready"})
            return native_reply(context, commands)
        if phase == "work":
            self.work.setdefault(task["id"], []).append(context)
            return self.do_work(task, cwd, len(self.work[task["id"]]), context)
        if phase == "review":
            return native_reply(context, [{"type": "review", "task_id": task["id"], "verdict": "accept", "reason": "Read the exact tree."}])
        if phase == "checkpoint":
            return native_reply(context, [{"type": "checkpoint", "decision": "complete", "summary": "Done.", "next_goal": None,
                                           "scope_reference": context["objective"]["scope_reference"], "question": None}])
        if phase == "checkpoint_review":
            return native_reply(context, [{"type": "checkpoint_review", "verdict": "accept", "reason": "Compared.",
                                           "proposal_digest": context["objective"]["checkpoint_proposal"]["proposal_digest"]}])
        self.fail(phase)

    def do_work(self, task, cwd, attempt, context):
        for path in task["write_paths"]:
            (cwd / path).write_text(f"# {task['id']} attempt {attempt}\n")
        return native_reply(context, [complete(task["id"])])

    async def run_room(self):
        created = await self.create()
        await self.settle()
        state = await self.service.read_room(created["room"]["id"])
        return created["room"]["id"], state

    def canonical(self, room_id, path):
        [entry] = self.service._project(room_id).metadata_for_paths([path])
        return entry["owner"], entry["sha256"]

    async def test_a_work_call_edits_an_unowned_file_extends_and_is_accepted_without_replanning(self):
        # Catches the extension landing after the import (the new file is then refused as unowned and the
        # room stops or replans), or the file being left out of the reviewed result.
        def work(task, cwd, attempt, context):
            if task["id"] == "T1":
                (cwd / "main.py").write_text("VALUE = 2\n")
                (cwd / "util.py").write_text("def helper():\n    return 2\n")
                return native_reply(context, [extend("T1", ["util.py"]), complete("T1")])
            return ScopeExtensionService.do_work(self, task, cwd, attempt, context)
        self.do_work = work
        room_id, state = await self.run_room()
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        tasks = {task["id"]: task for task in state["team"]["tasks"]}
        self.assertEqual((tasks["T1"]["status"], tasks["T1"]["write_paths"]), ("accepted", ["main.py", "util.py"]))
        self.assertEqual(sorted(file["path"] for file in tasks["T1"]["result_files"]), ["main.py", "util.py"])
        self.assertEqual(self.canonical(room_id, "util.py"),
                         ("claude", hashlib.sha256(b"def helper():\n    return 2\n").hexdigest()))
        self.assertEqual(len(self.work["T1"]), 1, "accepted on the first reply, no correction call")
        kinds = [event["kind"] for event in state["events"]]
        self.assertEqual([kind for kind in kinds if kind.startswith("internal_replan")], [])
        self.assertNotIn("native_response_rejected", kinds)
        [event] = [event for event in state["events"] if event["kind"] == "task_scope_extended"]
        self.assertEqual((event["sender"], event["task_id"], event["paths"]), ("claude", "T1", ["util.py"]))
        self.assertIn("extend{type,task_id,write_paths:[the new paths]}", self.fake.calls[0]["prompt"])

    async def test_a_file_another_unfinished_task_lists_is_taken_in_the_same_reply(self):
        # Catches the extend being refused (team_extend_path_held) and sent back for a correction
        # round, when T2 (codex, after T1) also lists notes.md.
        def work(task, cwd, attempt, context):
            if task["id"] == "T1":
                (cwd / "main.py").write_text("VALUE = 2\n")
                (cwd / "notes.md").write_text("Rewritten by T1.\n")
                return native_reply(context, [extend("T1", ["notes.md"]), complete("T1")])
            self.assertEqual((cwd / "notes.md").read_text(), "Rewritten by T1.\n", "T2 starts on T1's result")
            return ScopeExtensionService.do_work(self, task, cwd, attempt, context)
        self.do_work = work
        # T2 must be codex's when T1 runs, so the file is listed by another partner's unfinished task.
        self.enterContext(work_after_every_planner(self.service))
        room_id, state = await self.run_room()
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        tasks = {task["id"]: task for task in state["team"]["tasks"]}
        self.assertEqual((tasks["T1"]["write_paths"], tasks["T2"]["write_paths"]), (["main.py", "notes.md"], ["notes.md"]))
        self.assertEqual((tasks["T1"]["status"], tasks["T2"]["status"]), ("accepted", "accepted"))
        self.assertEqual(len(self.work["T1"]), 1, "accepted on the first reply, no correction call")
        self.assertEqual([event for event in state["events"] if event["kind"] == "native_response_rejected"], [])
        self.assertEqual(self.canonical(room_id, "notes.md"), ("codex", hashlib.sha256(b"# T2 attempt 1\n").hexdigest()))

    async def test_a_finished_tasks_file_another_present_partner_wrote_moves_with_the_extension(self):
        # Catches extend refusing a file only because a present partner wrote it in finished work:
        # nobody else is editing it, so it moves to the extending task by grant and imports.
        self.plan = [("T1", "codex", ["notes.md"], []), ("T2", "claude", ["main.py"], ["T1"])]

        def work(task, cwd, attempt, context):
            if task["id"] == "T2":
                (cwd / "main.py").write_text("VALUE = 2\n")
                (cwd / "notes.md").write_text("Claude's take.\n")
                return native_reply(context, [extend("T2", ["notes.md"]), complete("T2")])
            return ScopeExtensionService.do_work(self, task, cwd, attempt, context)
        self.do_work = work
        room_id, state = await self.run_room()
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        tasks = {task["id"]: task for task in state["team"]["tasks"]}
        self.assertEqual((tasks["T2"]["status"], tasks["T2"]["write_paths"]), ("accepted", ["main.py", "notes.md"]))
        self.assertEqual(len(self.work["T2"]), 1, "no correction round")
        self.assertFalse(any(event["kind"] == "native_response_rejected" for event in state["events"]))
        self.assertEqual(self.canonical(room_id, "notes.md"), ("claude", hashlib.sha256(b"Claude's take.\n").hexdigest()))


if __name__ == "__main__":
    unittest.main()
