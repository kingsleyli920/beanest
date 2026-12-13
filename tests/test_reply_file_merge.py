"""In a room whose partners reply with whole files, results that change one file merge as in a native room.

A native result that lands after another changed the same file is merged the way
git merges it, and a real conflict goes back to the partner whose result landed
later. A reply room refused both: a file outside the task stopped the room with
team_scope_conflict, and a file another result changed meanwhile stopped it with
project_file_conflict.

Real SQLite, real project storage and the real job loop; only the partner
transport is fake (see test_team_service). Run 1 writes main.py; in run 2 the
"checks" task also changes main.py while the "main" task changes it too.
"""
import asyncio
import unittest

from tests import test_team_runs as runs
from tests import test_team_service as fixtures
from tests.test_project_edits import edit

BASE = "".join(f"LINE_{number} = {number}\n" for number in range(1, 9))


class Scenario(fixtures.TeamScenario):
    async def __call__(self, agent, context):
        if context["job"]["job_phase"] == "review":
            identifier = context["task"]["id"]
            self.reviews.append((agent, identifier, context["task"]["result_version"]))
            return fixtures.reply(context, commands=[{"type": "review", "task_id": identifier,
                "verdict": "accept", "reason": "Checked the delivered files."}])
        return await super().__call__(agent, context)


class ReplyFileMerge(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = runs.TeamRunTests.asyncSetUp
    asyncTearDown = runs.TeamRunTests.asyncTearDown
    settle = runs.TeamRunTests.settle
    next_run = runs.TeamRunTests.next_run

    async def run_two(self, work, *, proposals=None, first=None):
        proposals = proposals or [fixtures.task("main", "main.py"), fixtures.task("checks", "checks.py")]
        owners = {"main": "claude", "checks": "codex"}
        self.provider.handler = Scenario(self, proposals, owners, {"main": BASE, "checks": "EXPECTED = 1\n"}, work=first)
        created = await self.service.create_room("Initial goal", "all", "initial", collaboration=True, mode="python_artifacts")
        await self.settle()
        self.room_id = created["room"]["id"]
        source = await self.service.read_room(self.room_id)
        self.assertEqual(source["team"]["phase"], "ready_for_user")
        self.base_revision = source["project"]["revision"]
        self.scenario = Scenario(self, proposals, owners, {}, work=work)
        self.provider.handler = self.scenario
        await self.next_run(source, 2)
        await self.settle()
        return await self.service.read_room(self.room_id)

    def shared(self, path):
        files = self.service._project(self.room_id).snapshot()["files"]
        return next(file["content"] for file in files if file["path"] == path)

    async def landed(self, text):
        """Wait, as a slow partner would, until the other result is in the shared copy."""
        for _ in range(300):
            if text in self.shared("main.py"):
                return
            await asyncio.sleep(0.01)
        self.fail("the other result never landed")

    def own(self, context, *, main, extend=True):
        commands = ([{"type": "extend", "task_id": "checks", "write_paths": ["main.py"]}] if extend else [])
        return fixtures.reply(context, commands=commands + [{"type": "complete", "task_id": "checks",
            "result": "Updated the checks and the last value they read."}],
            files=[fixtures.changed_file(context, "checks.py", "EXPECTED = 2\n"),
                   fixtures.changed_file(context, "main.py", main)])

    async def test_a_file_outside_the_task_joins_it_as_in_a_native_room(self):
        # Catches the reply room stopping on team_scope_conflict for a file its task did not list.
        async def work(agent, context, attempt):
            if agent == "claude":
                return fixtures.reply(context, commands=[{"type": "complete", "task_id": "main",
                                                          "result": "main.py needs no change this round."}])
            return self.own(context, main=BASE.replace("LINE_8 = 8", "LINE_8 = 800"), extend=False)
        final = await self.run_two(work)
        self.assertEqual(final["team"]["phase"], "ready_for_user", final["team"].get("stop_reason"))
        self.assertEqual(self.shared("main.py"), BASE.replace("LINE_8 = 8", "LINE_8 = 800"))
        checks = next(task for task in final["team"]["tasks"] if task["id"] == "checks")
        self.assertEqual(checks["write_paths"], ["checks.py", "main.py"])
        self.assertEqual(self.shared("checks.py"), "EXPECTED = 2\n")

    async def test_changes_at_different_places_of_one_file_both_land(self):
        # Catches the later result stopping the room on project_file_conflict, or overwriting the earlier one.
        async def work(agent, context, attempt):
            if agent == "claude":
                return fixtures.reply(context, commands=[{"type": "complete", "task_id": "main", "result": "Raised the first value."}],
                                      files=[fixtures.changed_file(context, "main.py", BASE.replace("LINE_1 = 1", "LINE_1 = 100"))])
            await self.landed("LINE_1 = 100")
            self.assertEqual(context["project"]["revision"], self.base_revision, "this reply starts from before the other landed")
            return self.own(context, main=BASE.replace("LINE_8 = 8", "LINE_8 = 800"))
        final = await self.run_two(work)
        self.assertEqual(final["team"]["phase"], "ready_for_user", final["team"].get("stop_reason"))
        self.assertEqual(self.shared("main.py"), BASE.replace("LINE_1 = 1", "LINE_1 = 100").replace("LINE_8 = 8", "LINE_8 = 800"))
        self.assertEqual(self.shared("checks.py"), "EXPECTED = 2\n")
        merges = [event for event in final["events"] if event["kind"] == "native_results_merged"]
        self.assertEqual([(event["provider"], event["merged"], event["conflicts"]) for event in merges],
                         [("codex", ["main.py"], [])])
        self.assertEqual(self.scenario.work_calls["checks"], 1)
        self.assertFalse(any(event["kind"] == "merge_conflict_handed_back" for event in final["events"]))

    async def test_a_literal_edit_to_another_partners_file_joins_the_task_and_merges(self):
        # Replaces the retired test_cross_owner_task_scope_is_rejected_before_publish: an edit to a
        # file another partner wrote and another task lists now joins this task, and lands merged.
        async def work(agent, context, attempt):
            if agent == "claude":
                return fixtures.reply(context, commands=[{"type": "complete", "task_id": "main", "result": "Raised the first value."}],
                                      files=[fixtures.changed_file(context, "main.py", BASE.replace("LINE_1 = 1", "LINE_1 = 100"))])
            await self.landed("LINE_1 = 100")
            sources = {file["path"]: file for file in context["project"]["files"]}
            return {**fixtures.reply(context, commands=[{"type": "complete", "task_id": "checks", "result": "Raised the last value."}]),
                    "edits": [edit(sources["checks.py"], "EXPECTED = 1", "EXPECTED = 2"),
                              edit(sources["main.py"], "LINE_8 = 8", "LINE_8 = 800")]}
        final = await self.run_two(work)
        self.assertEqual(final["team"]["phase"], "ready_for_user", final["team"].get("stop_reason"))
        self.assertEqual(self.shared("main.py"), BASE.replace("LINE_1 = 1", "LINE_1 = 100").replace("LINE_8 = 8", "LINE_8 = 800"))
        self.assertEqual(self.shared("checks.py"), "EXPECTED = 2\n")
        checks = next(task for task in final["team"]["tasks"] if task["id"] == "checks")
        self.assertEqual(checks["write_paths"], ["checks.py", "main.py"])

    async def test_a_file_its_own_task_lists_merges_after_another_partner_took_it(self):
        # Catches the merged reply being refused as project_owner_conflict: here "checks" listed
        # main.py and its partner wrote it last when the call began, so no grant covered it once
        # the other partner's result (main.py outside its task) landed on it meanwhile.
        proposals = [fixtures.task("main", "notes.py"), {**fixtures.task("checks", "checks.py"), "write_paths": ["checks.py", "main.py"]}]

        async def first(agent, context, attempt):
            if agent == "codex":
                return fixtures.reply(context, commands=[{"type": "complete", "task_id": "checks", "result": "Wrote both files."}],
                                      files=[fixtures.changed_file(context, "checks.py", "EXPECTED = 1\n"),
                                             fixtures.changed_file(context, "main.py", BASE)])
            return fixtures.reply(context, commands=[{"type": "complete", "task_id": "main", "result": "Wrote the notes."}],
                                  files=[fixtures.changed_file(context, "notes.py", "NOTES = 1\n")])

        async def work(agent, context, attempt):
            if agent == "claude":
                return fixtures.reply(context, commands=[{"type": "complete", "task_id": "main", "result": "Raised the first value."}],
                                      files=[fixtures.changed_file(context, "main.py", BASE.replace("LINE_1 = 1", "LINE_1 = 100"))])
            await self.landed("LINE_1 = 100")
            return self.own(context, main=BASE.replace("LINE_8 = 8", "LINE_8 = 800"), extend=False)
        final = await self.run_two(work, proposals=proposals, first=first)
        self.assertEqual(final["team"]["phase"], "ready_for_user", final["team"].get("stop_reason"))
        self.assertEqual(self.shared("main.py"), BASE.replace("LINE_1 = 1", "LINE_1 = 100").replace("LINE_8 = 8", "LINE_8 = 800"))
        self.assertEqual(self.scenario.work_calls["checks"], 1)

    async def test_a_conflict_on_the_same_lines_goes_back_to_the_later_partner(self):
        # Catches the conflict stopping the room or asking the user, part of the conflicted reply
        # landing, or the later partner getting the task back without both versions to merge.
        seen = []

        async def work(agent, context, attempt):
            if agent == "claude":
                return fixtures.reply(context, commands=[{"type": "complete", "task_id": "main", "result": "Raised the first value."}],
                                      files=[fixtures.changed_file(context, "main.py", BASE.replace("LINE_1 = 1", "LINE_1 = 100"))])
            if attempt == 1:
                await self.landed("LINE_1 = 100")
                return self.own(context, main=BASE.replace("LINE_1 = 1", "LINE_1 = 111"))
            files = {file["path"]: file["content"] for file in context["project"]["files"]}
            seen.append((context["task"].get("help_result") or "", files["main.py"], files["checks.py"]))
            return self.own(context, main=files["main.py"].replace("LINE_1 = 100", "LINE_1 = 211"))
        final = await self.run_two(work)
        self.assertEqual(final["team"]["phase"], "ready_for_user", final["team"].get("stop_reason"))
        self.assertEqual(self.scenario.work_calls["checks"], 2)
        handed = [event for event in final["events"] if event["kind"] == "merge_conflict_handed_back"]
        self.assertEqual([(event["task_id"], event["owner"], event["paths"]) for event in handed], [("checks", "codex", ["main.py"])])
        note, main, checks = seen[0]
        self.assertIn("LINE_1 = 100", note)
        self.assertIn("LINE_1 = 111", note)
        self.assertIn("<<<<<<<", note)
        self.assertEqual(main, BASE.replace("LINE_1 = 1", "LINE_1 = 100"), "the second call starts from the landed result")
        self.assertEqual(checks, "EXPECTED = 1\n", "nothing of the conflicted reply landed")
        self.assertEqual(self.shared("main.py"), BASE.replace("LINE_1 = 1", "LINE_1 = 211"))
        self.assertEqual(self.shared("checks.py"), "EXPECTED = 2\n")


if __name__ == "__main__":
    unittest.main()
