"""Two partners may change one file at once; their results are merged as git merges.

Real SQLite boards, real private git trees and the real room service; only the
partner replies are fake. Before this rule, a plan listing one file in two
independent tasks was refused (team_write_path_conflict), the pool would not
hand out a task whose file another partner held, and a result touching such a
file failed (native_changes_not_imported).
"""
import asyncio
from pathlib import Path
import unittest

from tests import test_native_room_service as native
from tests.test_team_store import proposal

APP = ("def alpha():\n    return 1\n\n\n"
       "def middle():\n    return 0\n\n\n"
       "def beta():\n    return 2\n")


class SharedFileMergeTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = native.NativeRoomServiceTests.asyncTearDown
    handler = native.NativeRoomServiceTests.handler
    create = native.NativeRoomServiceTests.create
    settle = native.NativeRoomServiceTests.settle

    async def asyncSetUp(self):
        await native.NativeRoomServiceTests.asyncSetUp(self)
        # A project with a file long enough for two changes at different places.
        self.source = self.root / "app-source"
        self.source.mkdir()
        (self.source / "app.py").write_text(APP)
        (self.source / "notes.md").write_text("Original notes.\n")
        self.registration = await self.service.register_project("App", str(self.source), selection_kind="folder")
        native.planned_owners(self.service, after_the_author=True)

    def racing(self, state, first, second, *, paths=("app.py",), first_paths=None, resolve=None):
        """T1 and T2 each change app.py from the same starting revision; T1's result lands first.

        first/second map app.py's text to what that task writes. resolve, given the
        text T2 finds when its task comes back, returns what it writes then.
        """
        original = self.handler

        async def wait_for(condition):
            for _ in range(250):
                if condition():
                    return True
                await asyncio.sleep(0.02)
            return False

        def landed(revision):
            room = state.get("room")
            return room is not None and self.service._project(room).metadata_snapshot()["revision"] > revision

        async def handler(agent, context, cwd):
            phase, board, task = context["job"]["job_phase"], context["team"], context["task"]
            if phase in {"plan", "coordinate"}:
                commands = []
                if not board["tasks"] and agent == board["plan_author"]:
                    commands += [proposal("T1", paths=list(paths if first_paths is None else first_paths), capability="python"),
                                 {"type": "claim", "task_id": "T1"},
                                 proposal("T2", paths=list(paths), capability="python")]
                elif agent != board["plan_author"] and any(item["id"] == "T2" and not item["owner"] for item in board["tasks"]):
                    commands.append({"type": "claim", "task_id": "T2"})
                if board["tasks"] or commands:
                    commands.append({"type": "plan_ready"})
                return native.native_reply(context, commands)
            if phase == "work" and task["id"] == "T1":
                state["work"].append(("T1", agent))
                # Both start from the same shared copy: T2's tree exists before T1 lands.
                await wait_for(lambda: state["t2_started"])
                (cwd / "app.py").write_text(first((cwd / "app.py").read_text()))
                return native.native_reply(context, [{"type": "complete", "task_id": "T1", "result": "Changed alpha."}])
            if phase == "work" and task["id"] == "T2":
                state["work"].append(("T2", agent))
                current = (cwd / "app.py").read_text()
                if not state["t2_started"]:
                    state["t2_started"] = True
                    await wait_for(lambda: landed(context["proposal_base_revision"]))
                    (cwd / "app.py").write_text(second(current))
                    return native.native_reply(context, [{"type": "complete", "task_id": "T2", "result": "Changed my part."}])
                state["returned"].append({"text": current, "note": task.get("help_result"),
                                          "conflicts": (context.get("native_workspace") or {}).get("conflicts")})
                (cwd / "app.py").write_text(resolve(current))
                return native.native_reply(context, [{"type": "complete", "task_id": "T2", "result": "Merged both changes."}])
            if phase == "review":
                return native.native_reply(context, [{"type": "review", "task_id": task["id"], "verdict": "accept",
                                                      "reason": "Read the exact result."}])
            return original(agent, context, cwd)
        return handler

    async def run_room(self, state, handler):
        self.fake.handler = handler
        created = await self.create()
        state["room"] = created["room"]["id"]
        await self.settle()
        result = await self.service.read_room(state["room"])
        shared = self.service._project(state["room"]).files_for_paths(["app.py"])[0]["content"]
        return result, shared

    @staticmethod
    def fresh():
        return {"t2_started": False, "work": [], "returned": []}

    async def test_two_independent_tasks_changing_one_file_at_different_places_both_land(self):
        # Catches a plan with one file in two independent tasks being refused, the pool
        # holding T2 back while T1 has the file, or the later result being rejected.
        state = self.fresh()
        handler = self.racing(state, lambda text: text.replace("return 1", "return 10"),
                              lambda text: text.replace("return 2", "return 20"))
        result, shared = await self.run_room(state, handler)
        tasks = {task["id"]: task for task in result["team"]["tasks"]}
        self.assertEqual((tasks["T1"]["status"], tasks["T2"]["status"]), ("accepted", "accepted"), result["team"])
        self.assertEqual((tasks["T1"]["write_paths"], tasks["T2"]["write_paths"]), (["app.py"], ["app.py"]))
        self.assertEqual(shared, "def alpha():\n    return 10\n\n\n"
                                 "def middle():\n    return 0\n\n\n"
                                 "def beta():\n    return 20\n")
        self.assertEqual(result["objective"]["status"], "complete")
        # Each worked once from the same start; nobody's result was sent back.
        self.assertEqual(sorted(name for name, _ in state["work"]), ["T1", "T2"])
        self.assertEqual(state["returned"], [])
        merges = [event for event in result["events"] if event["kind"] == "native_results_merged"]
        self.assertEqual([(event["task_id"], event["merged"], event["conflicts"]) for event in merges], [("T2", ["app.py"], [])])
        self.assertEqual([job["error"] for job in result["jobs"] if job["error"]], [])

    async def test_a_real_conflict_goes_back_to_the_later_partner_who_resolves_it(self):
        # Catches a conflict on the same lines rejecting the later result, stopping the
        # room, asking the user, or importing a file that still holds conflict markers.
        state = self.fresh()

        def resolve(text):
            self.assertIn("<<<<<<< your private copy", text)
            self.assertIn(">>>>>>> shared copy (merged first)", text)
            return APP.replace("return 1", "return 10 + 30")
        handler = self.racing(state, lambda text: text.replace("return 1", "return 10"),
                              lambda text: text.replace("return 1", "return 30"), resolve=resolve)
        result, shared = await self.run_room(state, handler)
        tasks = {task["id"]: task for task in result["team"]["tasks"]}
        self.assertEqual((tasks["T1"]["status"], tasks["T2"]["status"]), ("accepted", "accepted"), result["team"])
        self.assertEqual(shared, APP.replace("return 1", "return 10 + 30"))
        self.assertEqual(result["objective"]["status"], "complete")
        # T2 came back once, as its own task's next step, with the conflict scene in its tree.
        self.assertEqual(len(state["returned"]), 1)
        back = state["returned"][0]
        self.assertEqual(back["text"], "def alpha():\n"
                                       "<<<<<<< your private copy\n    return 30\n"
                                       "=======\n    return 10\n"
                                       ">>>>>>> shared copy (merged first)\n\n\n"
                                       "def middle():\n    return 0\n\n\n"
                                       "def beta():\n    return 2\n")
        self.assertIn("merge conflict", back["note"])
        self.assertEqual([(item["path"], item["kind"], item.get("markers")) for item in back["conflicts"]],
                         [("app.py", "concurrent_changes", True)])
        self.assertEqual(Path(back["conflicts"][0]["incoming_path"]).read_text(), APP.replace("return 1", "return 10"))
        self.assertEqual(Path(back["conflicts"][0]["yours_path"]).read_text(), APP.replace("return 1", "return 30"))
        self.assertEqual([state["work"][index][1] for index, (name, _) in enumerate(state["work"]) if name == "T2"],
                         [tasks["T2"]["owner"]] * 2)
        kinds = [event["kind"] for event in result["events"]]
        self.assertEqual(kinds.count("merge_conflict_handed_back"), 1)
        self.assertNotIn("needs_user", [result["objective"]["status"]])
        # The marker text never reached the shared copy at any revision.
        project = self.service._project(state["room"])
        for revision in range(1, project.metadata_snapshot()["revision"] + 1):
            listed = {file["path"] for file in project.metadata_snapshot(revision)["files"]}
            if "app.py" in listed:
                self.assertNotIn("<<<<<<<", project.files_for_paths(["app.py"], revision=revision)[0]["content"])
        self.assertEqual([job["error"] for job in result["jobs"] if job["error"]], [])

    async def test_a_resolution_still_holding_markers_is_not_published(self):
        # Catches resolved_conflicts letting the marker text through.
        state = self.fresh()
        attempts = []

        def resolve(text):
            attempts.append(text)
            return text if len(attempts) == 1 else APP.replace("return 1", "return 40")
        handler = self.racing(state, lambda text: text.replace("return 1", "return 10"),
                              lambda text: text.replace("return 1", "return 30"), resolve=resolve)
        original = handler

        async def claims_resolved(agent, context, cwd):
            reply = await original(agent, context, cwd)
            if context["job"]["job_phase"] == "work" and context["task"]["id"] == "T2" and len(attempts) == 1:
                reply["resolved_conflicts"] = ["app.py"]
            return reply
        result, shared = await self.run_room(state, claims_resolved)
        self.assertEqual(shared, APP.replace("return 1", "return 40"))
        self.assertGreaterEqual(len(state["returned"]), 2)
        project = self.service._project(state["room"])
        for revision in range(1, project.metadata_snapshot()["revision"] + 1):
            if "app.py" in {file["path"] for file in project.metadata_snapshot(revision)["files"]}:
                self.assertNotIn("<<<<<<<", project.files_for_paths(["app.py"], revision=revision)[0]["content"])
        self.assertEqual(result["objective"]["status"], "complete")


    async def test_a_task_listing_no_files_changes_one_another_task_lists_and_completes(self):
        # Catches write_paths acting as a declaration or a lock: T1 lists nothing, changes
        # app.py while T2 (another partner, unfinished) lists it, and still lands at once.
        state = self.fresh()
        handler = self.racing(state, lambda text: text.replace("return 1", "return 10"),
                              lambda text: text.replace("return 2", "return 20"), first_paths=[])
        result, shared = await self.run_room(state, handler)
        tasks = {task["id"]: task for task in result["team"]["tasks"]}
        self.assertEqual((tasks["T1"]["status"], tasks["T2"]["status"]), ("accepted", "accepted"), result["team"])
        self.assertEqual(tasks["T1"]["write_paths"], ["app.py"])
        self.assertEqual(shared, APP.replace("return 1", "return 10").replace("return 2", "return 20"))
        self.assertEqual(sorted(name for name, _ in state["work"]), ["T1", "T2"])
        self.assertEqual([job["error"] for job in result["jobs"] if job["error"]], [])
        self.assertEqual(result["objective"]["status"], "complete")


class NoDeclaredFilesTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = native.NativeRoomServiceTests.asyncSetUp
    asyncTearDown = native.NativeRoomServiceTests.asyncTearDown
    handler = native.NativeRoomServiceTests.handler
    create = native.NativeRoomServiceTests.create
    settle = native.NativeRoomServiceTests.settle

    async def test_a_task_listing_no_files_changes_one_and_completes(self):
        # Catches write_paths acting as a required declaration: the changed file joins the
        # task and lands, with no correction round. (This also held before; kept as a guard.)
        original = self.handler
        calls = []

        def handler(agent, context, cwd):
            phase, board, task = context["job"]["job_phase"], context["team"], context["task"]
            if phase in {"plan", "coordinate"}:
                commands = []
                if not board["tasks"] and agent == board["plan_author"]:
                    commands += [proposal("T1", paths=[], capability="python"), {"type": "claim", "task_id": "T1"}]
                if board["tasks"] or commands:
                    commands.append({"type": "plan_ready"})
                return native.native_reply(context, commands)
            if phase == "work":
                calls.append(task["id"])
                (cwd / "main.py").write_text("VALUE = 2\n")
                return native.native_reply(context, [{"type": "complete", "task_id": task["id"], "result": "Updated main."}])
            if phase == "review":
                return native.native_reply(context, [{"type": "review", "task_id": task["id"], "verdict": "accept",
                                                      "reason": "Read the exact result."}])
            return original(agent, context, cwd)
        self.fake.handler = handler
        created = await self.create()
        await self.settle()
        result = await self.service.read_room(created["room"]["id"])
        task = result["team"]["tasks"][0]
        self.assertEqual((task["status"], task["write_paths"]), ("accepted", ["main.py"]))
        self.assertEqual(calls, ["T1"])
        self.assertEqual(self.service._project(created["room"]["id"]).files_for_paths(["main.py"])[0]["content"], "VALUE = 2\n")
        self.assertEqual(result["objective"]["status"], "complete")

    async def test_a_read_only_room_still_writes_nothing(self):
        # Catches a read-only room handing a partner's tool write permission, or the merge path or the
        # dropped write_paths check opening a way to write under read-only permission: a work call that
        # changes a file its task does not list, whether it names the file in an extend or not, would
        # have the file join its task and land. Tasks that list no file are handed out in a read-only
        # room (they only run commands); the fake tool here writes anyway, as one ignoring its sandbox.
        works = []

        def handler(agent, context, cwd):
            phase, board, task = context["job"]["job_phase"], context["team"], context["task"]
            if phase in {"plan", "coordinate", "review", "help"}:
                (cwd / "notes.md").write_text(f"Rewritten by {agent} while {phase}.\n")
            if phase in {"plan", "coordinate"}:
                commands = []
                if not board["tasks"] and agent == board["plan_author"]:
                    commands += [proposal("T1", paths=[], capability="python"), {"type": "claim", "task_id": "T1"}]
                if board["tasks"] or commands:
                    commands.append({"type": "plan_ready"})
                return native.native_reply(context, commands)
            if phase == "work":
                works.append(task["id"])
                (cwd / "main.py").write_text(f"VALUE = {len(works) + 1}\n")
                commands = [{"type": "complete", "task_id": task["id"], "result": "Changed main."}]
                if extend:
                    commands.insert(0, {"type": "extend", "task_id": task["id"], "write_paths": ["main.py"]})
                return native.native_reply(context, commands)
            if phase == "review":
                return native.native_reply(context, [{"type": "review", "task_id": task["id"], "verdict": "accept",
                                                      "reason": "Read the exact result."}])
            return native.NativeRoomServiceTests.handler(self, agent, context, cwd)
        self.fake.handler = handler
        for extend in (False, True):
            with self.subTest(extend=extend):
                works.clear()
                self.fake.calls.clear()
                created = await self.create(permission="read_only")
                await self.settle()
                room = created["room"]["id"]
                result = await self.service.read_room(room)
                self.assertTrue(works, "a work call ran")
                self.assertEqual({call["permission"] for call in self.fake.calls}, {"read_only"},
                                 "every tool call was started read-only")
                project = self.service._project(room)
                self.assertEqual(project.metadata_snapshot()["revision"], 1)
                self.assertEqual([file["content"] for file in project.files_for_paths(["main.py", "notes.md"])],
                                 ["VALUE = 1\n", "Original notes.\n"])
                self.assertEqual(((self.source / "main.py").read_text(), (self.source / "notes.md").read_text()),
                                 ("VALUE = 1\n", "Original notes.\n"))
                task = result["team"]["tasks"][0]
                self.assertEqual((task["write_paths"], task["result_version"]), ([], 0))
                # Refused where the changes are collected, before any extend is weighed.
                errors = [job["error"] for job in result["jobs"] if job["kind"] == "team_work"]
                self.assertEqual(errors[0], "native_changes_not_imported")

if __name__ == "__main__":
    unittest.main()
