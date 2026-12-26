"""A native call's prompt carries what the call is about; the rest is in its context file.

Catches: every call to a partner CLI pushing the whole board and its history,
400,000 to 800,000 characters in real rooms (every task's description, result
and files, the last two rounds' deliveries, the objective's baseline, each
execution's binding, every user request). The partner's resumed session took
each copy in again and compacted after nearly every call, losing its own work.

The service tests drive the real job loop, storage and private trees with only
the transport synthetic (no model, no real CLI); the CLI tests run a fictional
CLI as a real child process.
"""
import asyncio
import copy
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from local_agent_coordinator import dsh_acp, job_progress, kimi_acp, native_adapters, room_prompts
from local_agent_coordinator.execution_policy import task_settled
from local_agent_coordinator.room_service import RoomService
from tests import test_native_adapters as adapter_tests
from tests import test_task_pool as pool
from tests import test_team_service as team_service

native = pool.native

FILLER = "Keep the record format the readers already use and note every edge case found. "


def description(task_id):
    return f"DESC-{task_id}-START " + FILLER * 25 + f"DESC-{task_id}-END"


def result_text(task_id):
    return f"RESULT-{task_id}-START " + FILLER * 40 + f"RESULT-{task_id}-END"


OTHERS = [f"T{number}" for number in range(1, 13)] + ["T14"]
OWN_PATHS = [f"src/part/file_{number:02d}.py" for number in range(60)]
WIDE_PATHS = [f"lib/wide/file_{number:02d}.py" for number in range(60)]
INDEX_FIELDS = {"id", "title", "owner", "status", "dependencies", "capability", "result_version", "write_paths"}


def proposals():
    paths = {task_id: [f"{task_id}.py"] for task_id in OTHERS} | {"T13": OWN_PATHS, "T14": WIDE_PATHS}
    return [{**native.proposal(task_id, paths=paths[task_id], capability="python",
                               dependencies=["T1"] if task_id == "T13" else []),
             "description": description(task_id)} for task_id in OTHERS + ["T13"]]


class OnDemandService(pool.PoolService):
    """T13 depends on T1; T1's call waits until the twelve other tasks have their results, so the
    T13 calls see a board where every other task carries a long description and a long result."""
    # The pool cases run in test_task_pool; here only the cases below.
    for name in [name for name in dir(pool.PoolService) if name.startswith("test_")]:
        locals()[name] = None

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.service.store.parallel_limits = lambda: {"claude": 3, "codex": 3}
        self.seen = {}  # phase -> what the T13 call of that phase saw while it ran

    async def handler(self, agent, context, cwd):
        member, phase, board, task = context["self"], context["job"]["job_phase"], context["team"], context["task"]
        if phase in {"plan", "coordinate"}:
            commands = []
            if not board["tasks"] and member == board["plan_author"]:
                await self.other_planners_done(member)
                commands = proposals()
            if board["tasks"] or commands:
                commands.append({"type": "plan_ready"})
            return native.native_reply(context, commands)
        if phase == "work" and task["id"] == "T1":
            await self.others_settled()
        if phase in {"work", "review"} and task["id"] == "T13":
            self.seen[phase] = self.observe(context, cwd)
        if phase == "work":
            for path in task["write_paths"]:
                (cwd / path).parent.mkdir(parents=True, exist_ok=True)
                (cwd / path).write_text(f"# {task['id']} by {member}\n")
            # request_review is a legacy hint; every result still gets independently reviewed.
            return native.native_reply(context, [{"type": "complete", "task_id": task["id"], "result": result_text(task["id"]),
                                                  "request_review": task["id"] == "T13"}])
        return await pool.PoolService.handler(self, agent, context, cwd)

    async def others_settled(self):
        for _ in range(1000):
            tasks = {task["id"]: task for task in (await self.state())["team"]["tasks"]}
            if all(task_settled(tasks[task_id]) for task_id in OTHERS[1:]):
                return
            await asyncio.sleep(0.01)
        self.fail("the other tasks never settled")

    def observe(self, context, cwd):
        """What a call sees while it runs: its prompt, the transport's arguments and the file it was told about."""
        call = next(call for call in reversed(self.fake.calls) if call["context"]["job"]["id"] == context["job"]["id"])
        path = context.get("context_file")
        seen = {"prompt": call["prompt"], "context": context, "cwd": cwd, "path": path,
                "transport_file": call.get("context_file"), "permission": call["permission"]}
        if path and os.path.exists(path):
            seen["file_mode"] = stat.S_IMODE(os.stat(path).st_mode)
            seen["directory_mode"] = stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode)
            with open(path, encoding="utf-8") as stream:
                seen["file"] = json.load(stream)
        return seen

    async def run_board(self):
        await self.create(["claude", "codex"])
        await self.settle()
        self.assertIn("work", self.seen, "the T13 work call ran")
        self.assertIn("review", self.seen, "the T13 review call ran")
        return self.seen

    async def test_a_work_call_sends_its_own_task_whole_and_every_other_task_as_one_line(self):
        # Catches the whole board going out in every work call (other tasks' descriptions and results in
        # the prompt), or the call's own task or the task it depends on losing a field it needs.
        seen = (await self.run_board())["work"]
        prompt, context = seen["prompt"], seen["context"]
        self.assertIn(description("T13"), prompt)
        self.assertEqual(context["task"]["write_paths"], OWN_PATHS, "its own list stays whole past 40 entries")
        self.assertIn(description("T1"), prompt, "the task it depends on is sent in full")
        self.assertIn(result_text("T1"), prompt, "with its whole result")
        lines = {item["id"]: item for item in context["team"]["tasks"]}
        for task_id in OTHERS[1:]:
            self.assertEqual(lines[task_id]["title"], "Deliver " + task_id)
            self.assertEqual(lines[task_id]["status"], "accepted")
            self.assertNotIn(f"DESC-{task_id}-START", prompt)
            self.assertNotIn(f"RESULT-{task_id}-START", prompt)
        self.assertEqual(set(lines["T5"]), INDEX_FIELDS)
        # Another task's write_paths go as a count, short or long; its own stay whole in context.task.
        self.assertEqual(lines["T5"]["write_paths"], {"in_context_file": True, "count": 1})
        self.assertEqual(lines["T14"]["write_paths"], {"in_context_file": True, "count": 60})
        self.assertEqual(lines["T13"]["in_full"], "task")
        self.assertEqual(lines["T13"]["write_paths"], {"in_context_file": True, "count": 60})
        self.assertNotIn("lib/wide/file_00.py", prompt, "no other task's path is named")
        self.assertIn(room_prompts.ON_DEMAND_CONTEXT_INSTRUCTION, prompt)
        # About 27,000 characters of rules, 4,000 of its own task with its 60 paths, 5,500 of T1 in full,
        # 3,000 for the other thirteen lines and some 12,000 of call facts (members, pace, executions,
        # messages). The same board sent whole is over 110,000 characters, all of it in the file.
        self.assertLess(len(prompt), 60_000)
        self.assertGreater(len(json.dumps(seen["file"], ensure_ascii=False)), 110_000)

    async def test_a_review_call_carries_the_reviewed_task_whole(self):
        # Catches the reviewer losing what it judges: the task's description, acceptance, result or the
        # exact files and version it must inspect, while other tasks' details stay out of its prompt.
        seen = (await self.run_board())["review"]
        prompt, task = seen["prompt"], seen["context"]["task"]
        self.assertEqual(task["id"], "T13")
        self.assertEqual(task["description"], description("T13"))
        self.assertEqual(task["acceptance"], "A peer checks the concrete result and its evidence.")
        self.assertEqual(task["result"], result_text("T13"))
        self.assertEqual(task["result_version"], 1)
        self.assertEqual(sorted(item["path"] for item in task["result_files"]), OWN_PATHS)
        self.assertIn(result_text("T13"), prompt)
        self.assertIn(result_text("T1"), prompt, "the task it depends on")
        # A reviewer that finished tasks of its own starts this task in a new session, whose record (written
        # from the board) names the tasks it did; nothing else in the prompt carries another task's result.
        record = json.dumps(seen["context"].get("round_handoff") or {}, ensure_ascii=False)
        for task_id in OTHERS[1:]:
            self.assertEqual(prompt.count(f"RESULT-{task_id}-START"), record.count(f"RESULT-{task_id}-START"), task_id)

    async def test_the_context_file_holds_the_whole_board_and_belongs_to_the_call(self):
        # Catches information lost on the way to the file (another task's description or result, a whole
        # file list), a path the CLI is not given, a file others could read, or a file left after the call.
        seen = (await self.run_board())["work"]
        self.assertEqual(seen["transport_file"], Path(seen["path"]), "the CLI is given the path the prompt names")
        self.assertEqual((seen["file_mode"], seen["directory_mode"]), (0o600, 0o700))
        self.assertEqual(Path(seen["path"]).name, "context.json")
        whole = {item["id"]: item for item in seen["file"]["team"]["tasks"]}
        self.assertEqual(whole["T5"]["description"], description("T5"))
        self.assertEqual(whole["T5"]["result"], result_text("T5"), "whole, where the prompt used to send 600 characters")
        self.assertEqual(whole["T14"]["write_paths"], WIDE_PATHS)
        self.assertEqual(seen["file"]["task"]["write_paths"], OWN_PATHS)
        self.assertNotIn("context_file", seen["file"])
        for phase in ("work", "review"):
            self.assertFalse(os.path.exists(self.seen[phase]["path"]), "removed when the call ended")
            self.assertFalse(os.path.exists(os.path.dirname(self.seen[phase]["path"])))
        self.assertNotEqual(self.seen["work"]["path"], self.seen["review"]["path"], "each call has its own")

    async def test_the_file_is_never_a_project_change(self):
        # Catches the file landing in a private project tree, where the host would publish it with the
        # task's result, or find it later as a stray file and hand it to a partner to sort out.
        seen = (await self.run_board())["work"]
        self.assertFalse(Path(seen["path"]).is_relative_to(seen["cwd"].parent.parent), "outside every private tree")
        self.assertFalse(Path(seen["path"]).is_relative_to(self.source))
        state = await self.state()
        t13 = next(task for task in state["team"]["tasks"] if task["id"] == "T13")
        self.assertEqual(sorted(item["path"] for item in t13["result_files"]), OWN_PATHS)
        shared = [file["path"] for file in self.service._project(self.room_id).snapshot()["files"]]
        self.assertFalse([path for path in shared if path.endswith("context.json")])
        for partner in ("claude", "codex"):
            self.assertEqual(self.service._stranded_private_changes(self.room_id, partner), [])
        self.assertFalse(any(event["kind"] == "private_tidy_scheduled" for event in state["events"]))

    async def test_a_file_that_cannot_be_written_leaves_the_prompt_whole(self):
        # Catches a call told to look things up in a file that does not exist: without the file the prompt
        # must carry the board as it did before, every task in full.
        with patch.object(job_progress, "write_context_file", side_effect=OSError("disk full")):
            seen = (await self.run_board())["work"]
        self.assertIsNone(seen["path"])
        self.assertIsNone(seen["transport_file"])
        self.assertNotIn(room_prompts.ON_DEMAND_CONTEXT_INSTRUCTION, seen["prompt"])
        self.assertIn(description("T5"), seen["prompt"])


def recorded_context(phase):
    """A call's context in the shape the host builds, with the history that real rooms carried."""
    def files(folder, count):
        return [{"path": f"{folder}/unit-{number:03d}/sheet.png", "sha256": f"{number:064x}"} for number in range(count)]
    own = {"id": "T2", "title": "Deliver T2", "description": description("T2"), "acceptance": "Checked.",
           "owner": "claude", "status": "working", "dependencies": ["T1"], "capability": "python",
           "result_version": 0, "write_paths": ["art/own.py"], "result_files": None, "result": None}
    needed = {**own, "id": "T1", "title": "Deliver T1", "description": description("T1"), "dependencies": [],
              "status": "accepted", "result_version": 1, "result": result_text("T1"), "result_files": files("art/one", 3)}
    other = {**own, "id": "T3", "title": "Deliver T3", "description": description("T3"), "dependencies": [],
             "owner": "codex", "status": "review", "result_version": 2, "result": {"text": "RESULT-T3", "truncated": True},
             "result_files": files("art/three", 300), "write_paths": ["art/three.py"]}
    requests = [{"at": float(number), "recipient": "all", "text": f"REQUEST-{number} " + FILLER * (8 if number < 3 else 1)}
                for number in range(8)]
    return {"goal": "Ship it.", "self": "claude", "job": {"id": "job-1", "job_phase": phase, "task_id": "T2"},
            "team": {"phase": "working", "plan_author": "codex", "tasks": [needed, own, other]},
            "task": own if phase in {"work", "review", "help"} else None,
            "objective": {"original_goal": "Ship it.", "baseline": {"run_id": "r1", "revision": 4, "digest": "d" * 64,
                                                                   "files": files("art/base", 300), "verified": True}},
            "objective_user_requests": requests,
            "previous_deliveries": [{"run_id": "r1", "tasks": [{"id": "P1", "title": "Earlier", "result_version": 1,
                                                                "result_files": files("art/before", 300),
                                                                "result": {"text": "EARLIER", "truncated": False}}]}],
            "native_executions": [{"job_id": "j1", "status": "completed",
                                   "binding": {"revision": 3, "task_id": "T3", "files": files("art/three", 300)}}],
            "current_project_files": [{"path": f"m{number}.py", "sha256": "0" * 64, "owner": None} for number in range(100)],
            "host_authorized_transfer_paths": ["art/own.py", "art/taken.py"],
            "recent_visible_messages": [{"sender": "codex", "recipient": "all", "text": "On it."}]}


class OnDemandContext(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.host = types.SimpleNamespace(workspace=Path(self.temporary.name) / "workspaces")

    def tearDown(self):
        self.temporary.cleanup()

    def write(self, context):
        job = {"id": str(uuid4())}
        path = room_prompts.RoomPromptMixin._write_context_file(self.host, job, context)
        self.assertEqual(job["context_file"], path)
        with open(path, encoding="utf-8") as stream:
            return path, json.load(stream)

    def test_nothing_is_lost_baseline_deliveries_bindings_and_requests_are_whole_in_the_file(self):
        # Catches the move dropping anything: the file must hold exactly what the prompt held before it was
        # cut down (same keys, same values, no file list shortened), while the prompt holds a count.
        context = recorded_context("work")
        before = copy.deepcopy(context)
        path, written = self.write(context)
        self.assertEqual(written, json.loads(json.dumps(room_prompts._prompt_context(context), ensure_ascii=False)))
        self.assertEqual(len(written["objective"]["baseline"]["files"]), 300)
        self.assertEqual(len(written["previous_deliveries"][0]["tasks"][0]["result_files"]), 300)
        self.assertEqual(len(written["native_executions"][0]["binding"]["files"]), 300)
        self.assertEqual(written["objective_user_requests"][0]["text"], "REQUEST-0 " + FILLER * 8)
        sent = json.loads(room_prompts._context_json(room_prompts.on_demand_context(context, path)))
        self.assertEqual(context, before, "on_demand_context leaves the context it was given as it was")
        self.assertEqual(sent["context_file"], path)
        self.assertEqual(sent["objective"]["baseline"], {"run_id": "r1", "revision": 4, "digest": "d" * 64,
                                                         "files": {"in_context_file": True, "count": 300}, "verified": True})
        self.assertEqual(sent["previous_deliveries"], [{"run_id": "r1", "tasks": {"in_context_file": True, "count": 1}}])
        self.assertEqual(sent["native_executions"][0]["binding"]["files"], {"in_context_file": True, "count": 300})
        self.assertEqual(sent["native_executions"][0]["status"], "completed")
        self.assertEqual(sent["current_project_files"], {"in_context_file": True, "count": 100})
        self.assertEqual(written["host_authorized_transfer_paths"], ["art/own.py", "art/taken.py"])
        requests = sent["objective_user_requests"]
        self.assertEqual(len(requests), 8, "every request is still listed")
        self.assertEqual(requests[0]["text"], ("REQUEST-0 " + FILLER * 8)[:300])
        self.assertEqual((requests[0]["truncated"], requests[0]["omitted_characters"]), (True, 342))  # 642 - 300
        self.assertEqual(requests[3:], before["objective_user_requests"][3:], "the newest five and short ones whole")

    def test_a_call_about_one_task_keeps_that_task_and_what_it_depends_on(self):
        # Catches the bound task or its dependency cut to a line, or another task's details left in.
        sent = room_prompts.on_demand_context(recorded_context("review"), "/calls/x/context.json")
        lines = {item["id"]: item for item in sent["team"]["tasks"]}
        self.assertEqual(lines["T1"], recorded_context("review")["team"]["tasks"][0], "the dependency in full")
        self.assertEqual(lines["T2"], {"id": "T2", "title": "Deliver T2", "owner": "claude", "status": "working",
                                       "dependencies": ["T1"], "capability": "python", "result_version": 0,
                                       "write_paths": {"in_context_file": True, "count": 1}, "in_full": "task"})
        self.assertEqual(lines["T3"], {"id": "T3", "title": "Deliver T3", "owner": "codex", "status": "review",
                                       "dependencies": [], "capability": "python", "result_version": 2,
                                       "write_paths": {"in_context_file": True, "count": 1}})
        self.assertEqual(sent["task"]["write_paths"], ["art/own.py"], "its own list whole")
        self.assertEqual(sent["task"]["description"], description("T2"))

    def test_a_work_call_names_only_the_transfer_grants_its_task_does_not_already_list(self):
        # Catches a work call repeating, as host_authorized_transfer_paths, every path its own task already
        # lists (30,000 characters in one real call), or dropping a granted path the task does not list.
        context = recorded_context("work")
        context["task"] = {**context["task"], "write_paths": ["art/own.py", "art/own2.py"],
                           "result_files": [{"path": "art/made.py", "sha256": "1" * 64}]}
        context["host_authorized_transfer_paths"] = ["art/made.py", "art/own.py", "art/own2.py", "art/taken.py"]
        sent = room_prompts.on_demand_context(context, "/calls/x/context.json")
        self.assertEqual(sent["host_authorized_transfer_paths"],
                         {"in_context_file": True, "count": 4, "not_in_task": ["art/taken.py"]})
        context["host_authorized_transfer_paths"] = ["art/own.py", "art/own2.py"]
        self.assertEqual(room_prompts.on_demand_context(context, "/calls/x/context.json")["host_authorized_transfer_paths"],
                         {"in_context_file": True, "count": 2, "not_in_task": []})
        context["host_authorized_transfer_paths"] = []
        self.assertEqual(room_prompts.on_demand_context(context, "/calls/x/context.json")["host_authorized_transfer_paths"],
                         [], "no grant: nothing to point at")

    def test_the_lookup_commands_in_the_instruction_work_on_the_written_file(self):
        # Catches the instruction teaching a command that fails on the real file, or that finds the task
        # listing a file but not the task listing a folder the file is in (or claims a mere name prefix).
        context = recorded_context("work")
        context["team"]["tasks"][2] = {**context["team"]["tasks"][2], "write_paths": ["art/three.py", "art/three"]}
        path, _ = self.write(context)
        commands = re.findall(r"python3 -c '[^']*' \"\$BEANEST_CONTEXT_FILE\" \S+", room_prompts.ON_DEMAND_CONTEXT_INSTRUCTION)
        self.assertEqual(len(commands), 2, "one by task id, one by path")
        environment = {"BEANEST_CONTEXT_FILE": path, "PATH": os.path.dirname(sys.executable) + os.pathsep + "/usr/bin:/bin"}

        def run(command, argument=None):
            if argument is not None:
                command = command.rsplit(" ", 1)[0] + " " + argument
            done = subprocess.run(["/bin/sh", "-c", command], env=environment, capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            return done.stdout.strip()
        by_id, by_path = commands
        found = json.loads(run(by_id))   # as written: T3
        self.assertEqual([task["id"] for task in found], ["T3"])
        self.assertEqual(found[0]["description"], description("T3"))
        self.assertEqual(len(found[0]["result_files"]), 300, "whole in the file")
        self.assertEqual(run(by_path), "[]", "as written: src/app.py, which no task here lists")
        self.assertEqual(run(by_path, "art/three.py"), "['T3']", "a listed file")
        self.assertEqual(run(by_path, "art/three/unit-007/sheet.png"), "['T3']", "a file under a listed folder")
        self.assertEqual(run(by_path, "art/own.py"), "['T1', 'T2']", "every task that lists it (T1 copies T2's paths)")
        self.assertEqual(run(by_path, "art/threesome.py"), "[]", "a name that only starts like a listed folder")

    def test_a_call_over_the_whole_board_keeps_what_it_was_sent_and_gains_the_file(self):
        # Catches planning, answering the user or a checkpoint losing anything it reasons over: the
        # delivered files a checkpoint checks, the owners a plan allocates by, earlier rounds, every
        # request. Such a call is sent what it was sent before, its shortened lists now pointing at the file.
        # A correction or a call queued about one task can carry context.task in these phases too.
        cases = [(phase, bound) for phase in ("plan", "coordinate", "user", "checkpoint", "checkpoint_review")
                 for bound in (False, True)]
        for phase, bound in cases:
            with self.subTest(phase=phase, bound_task=bound):
                context = recorded_context(phase)
                if bound:
                    context["task"] = recorded_context("work")["task"]
                sent = room_prompts.on_demand_context(context, "/calls/x/context.json")
                executions = context["native_executions"]
                self.assertEqual(sent, {**context, "context_file": "/calls/x/context.json", "native_executions": [
                    {**executions[0], "binding": {**executions[0]["binding"], "files": {"in_context_file": True,
                                                                                         "count": 300}}}]},
                    "the same as before but an execution's binding files")
                shortened = json.loads(room_prompts._context_json(sent))
                self.assertEqual(shortened["team"]["tasks"][2]["result_files"]["count"], 300)
                self.assertEqual(len(shortened["current_project_files"]), 100)
                self.assertIn("every list is whole in the file named by context.context_file",
                              shortened["file_lists_shortened"])

    def test_a_prompt_without_a_context_file_is_built_as_before(self):
        # Catches a room that is not native (no tools, cannot read a file) getting the new note or markers.
        context = recorded_context("work")
        sent = json.loads(room_prompts._context_json(context))
        self.assertNotIn("context_file", sent)
        self.assertEqual(len(sent["current_project_files"]), 100)
        self.assertEqual(sent["team"]["tasks"][2]["description"], description("T3"))
        self.assertEqual(sent["file_lists_shortened"], (
            "A file list too long to send whole is shown as {shortened, count, first, folders}: how many files it "
            "holds, its first entries and how many of them each folder holds. context.task keeps its own lists whole, "
            "and another task's whole lists go to that task's own calls. Do not adjust the write_paths of a task "
            "whose list is shortened here."))

    def test_the_still_too_large_safety_net_works_on_a_cut_down_context(self):
        # Catches the CONTEXT_CHARACTERS fallback no longer applying once the context was cut down.
        context = recorded_context("work")
        context["task"] = {**context["task"], "write_paths": [f"own/{number:05d}/a.py" for number in range(40000)]}
        sent = json.loads(room_prompts._context_json(room_prompts.on_demand_context(context, "/calls/x/context.json")))
        self.assertEqual(sent["task"]["write_paths"]["count"], 40000)
        self.assertEqual(len(sent["task"]["write_paths"]["first"]), 1500)

    def test_the_file_is_written_whole_and_private_and_removed_with_its_directory(self):
        # Catches a half-written file a reader could see, one others could read, or a leftover directory.
        root = Path(self.temporary.name) / "calls"
        first = job_progress.write_context_file(root, "job-1", "{}")
        second = job_progress.write_context_file(root, "job-1", '{"a": 1}')
        self.assertEqual(first, second)
        self.assertEqual(json.loads(second.read_text()), {"a": 1})
        self.assertEqual(os.listdir(second.parent), ["context.json"], "no temporary file is left")
        self.assertEqual(stat.S_IMODE(second.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(second.parent.stat().st_mode), 0o700)
        with self.assertRaises(ValueError):
            job_progress.write_context_file(root, "../escape", "{}")
        job_progress.write_context_file(root, "job-2", "{}")
        job_progress.sweep_context_files(root, {"job-2"})
        self.assertEqual(os.listdir(root), ["job-2"])
        job_progress.remove_context_file(root, "job-2")
        job_progress.remove_context_file(root, "job-2")
        self.assertEqual(os.listdir(root), [])


class TextRoomUnchanged(team_service.TeamServiceTests):
    """A room without native tools: its partners cannot read a file, so they get the whole board as before."""
    for name in [name for name in dir(team_service.TeamServiceTests) if name.startswith("test_")]:
        locals()[name] = None

    async def test_a_room_without_native_tools_never_gets_a_context_file(self):
        # Catches the cut-down prompt or a context file reaching partners that have no tools to read it.
        proposals = [team_service.task("schema", "schema.py"), team_service.task("guide", "guide.py"),
                     team_service.task("summary", "summary.py", dependencies=["schema"])]
        contents = {item["id"]: "VALUE = " + str(index) + "\n" for index, item in enumerate(proposals, 11)}
        scenario = team_service.TeamScenario(self, proposals, {"schema": "claude", "guide": "codex", "summary": "claude"},
                                             contents)
        self.provider.handler = scenario
        with patch.object(room_prompts, "on_demand_context", side_effect=AssertionError("cut down")), \
                patch.object(job_progress, "write_context_file", side_effect=AssertionError("written")):
            created = await self.create()
            await self.settle()
        self.assertEqual(self.service.store.snapshot(created["room"]["id"])["team"]["phase"], "ready_for_user")
        work = [call["context"] for call in self.provider.calls if call["context"]["job"]["job_phase"] == "work"]
        self.assertEqual(len(work), 3)
        summary = next(context for context in work if context["task"]["id"] == "summary")
        self.assertEqual({item["id"]: item["description"] for item in summary["team"]["tasks"]},
                         {item["id"]: item["description"] for item in proposals}, "every task in full, as before")
        self.assertFalse(any("context_file" in call["context"] for call in self.provider.calls))
        self.assertFalse(os.path.exists(self.root / "native-context"))


class ContextFileReachesTheCli(unittest.IsolatedAsyncioTestCase):
    """Real child processes running a fictional CLI; nothing here reaches a model."""
    setUp = adapter_tests.NativeTests.setUp
    tearDown = adapter_tests.NativeTests.tearDown
    make_stub = adapter_tests.NativeTests.make_stub

    def recorder(self):
        out = self.root / "seen"
        return out, (f"open({str(out)!r}, 'w').write(json.dumps({{'file': os.environ.get('BEANEST_CONTEXT_FILE'), "
                     f"'argv': sys.argv[1:]}}))")

    async def test_claude_may_read_the_calls_directory_under_every_permission(self):
        # Catches Claude Code refusing the read: outside the working directories its file tools read only in
        # bypassPermissions, and never under --restricted, so the call's own directory must be added.
        directory = self.root / "calls" / "job-1"
        directory.mkdir(parents=True)
        target = directory / "context.json"
        target.write_text("{}")
        for permission in ("plan", "read_only", "workspace_write", "full_access"):
            with self.subTest(permission=permission):
                out, write = self.recorder()
                with self.make_stub([], agent="claude", before=write):
                    await asyncio.wait_for(native_adapters.invoke_native(
                        "claude", "hello", self.root, permission=permission, context_file=target), 10)
                seen = json.loads(out.read_text())
                self.assertEqual(seen["file"], str(target))
                self.assertIn("--add-dir", seen["argv"])
                index = seen["argv"].index("--add-dir")
                self.assertEqual(seen["argv"][index + 1], str(directory))
                self.assertTrue(seen["argv"][index + 2].startswith("--"), "a flag ends the directory list")

    async def test_codex_gets_the_variable_and_no_extra_flag(self):
        # Catches the path missing from Codex's shell; its sandboxes used here read anywhere already.
        target = self.root / "context.json"
        out, write = self.recorder()
        with self.make_stub([], agent="codex", before=write):
            await asyncio.wait_for(native_adapters.invoke_native(
                "codex", "hello", self.root, permission="read_only", context_file=target), 10)
        seen = json.loads(out.read_text())
        self.assertEqual(seen["file"], str(target))
        self.assertNotIn("--add-dir", seen["argv"])

    async def test_without_a_file_there_is_no_variable_and_no_directory(self):
        # Catches a stale path or a directory flag for a call that has no context file.
        out, write = self.recorder()
        with self.make_stub([], agent="claude", before=write):
            await asyncio.wait_for(native_adapters.invoke_native("claude", "hello", self.root, permission="plan"), 10)
        seen = json.loads(out.read_text())
        self.assertIsNone(seen["file"])
        self.assertNotIn("--add-dir", seen["argv"])

    async def test_kimi_and_dsh_get_the_path(self):
        # Catches the two partners that start their process elsewhere dropping the argument.
        target = self.root / "context.json"
        with patch.object(kimi_acp, "invoke_native", new=AsyncMock(return_value={"status": "completed"})) as kimi:
            await native_adapters.invoke_native("kimi", "hello", self.root, context_file=target)
        self.assertEqual(kimi.await_args.kwargs["context_file"], target)
        with patch.object(dsh_acp, "invoke_native", new=AsyncMock(return_value={"status": "completed"})) as dsh:
            await native_adapters.invoke_native("dsh", "hello", self.root, context_file=target)
        self.assertEqual(dsh.await_args.kwargs["context_file"], target)
        out = self.root / "kimi-seen"
        self.stub.write_text(f"#!{sys.executable}\nimport os\nopen({str(out)!r}, 'w').write(os.environ.get('BEANEST_CONTEXT_FILE', 'absent'))\n")
        self.stub.chmod(0o700)
        with patch.object(native_adapters.adapters, "find_kimi", return_value=str(self.stub)):
            process, connection = await kimi_acp.start(self.root, context_file=target)
            await asyncio.wait_for(process.wait(), 10)
            await connection.close()
        self.assertEqual(out.read_text(), str(target))


class LeftoversAtStart(unittest.TestCase):
    def test_a_new_service_removes_files_no_running_call_reads(self):
        # Catches context files of calls that ended with the service (a crash, a kill) piling up for good.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            left = job_progress.write_context_file(root / "native-context", str(uuid4()), "{}")
            service = RoomService(root / "rooms.sqlite3", root / "workspaces")
            try:
                self.assertFalse(left.exists())
                self.assertEqual(os.listdir(root / "native-context"), [])
            finally:
                service.store.close()


if __name__ == "__main__":
    unittest.main()
