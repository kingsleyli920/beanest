"""A result that meets a newer shared copy never stops the room.

A native result lands after other partners published: whatever only looks like
a conflict (the shared copy already holds the same bytes, or only moved on
around them) lands on the newer version at once, and a real conflict goes back
to its own partner while every other call runs to its end. Before this, a
result whose changed files the shared copy already held byte for byte was
published against the version its partner started from, the publish refused
it (project_file_conflict), and the whole objective stopped: every other call
was cut off as invoke_interrupted and a new run began.

Fictional project and partners on real SQLite, real private trees, real
merges and the real job loop; only the native transport is synthetic.
"""
import asyncio
import os
from pathlib import Path
import stat

from local_agent_coordinator.project_workspace import ProjectWorkspaceError
from local_agent_coordinator.room_service import RoomError
from local_agent_coordinator.team_store import PRIVATE_TIDY_TITLE
import test_confined_call_failure as confined
import test_task_pool as pool

plan = pool.plan


class PublishConflictHoldsTask(confined.ConfinedCallFailure):
    # Only the cases below; the confined cases run in their own module.
    locals().update({name: None for name in dir(confined.ConfinedCallFailure) if name.startswith("test_")})

    def shared(self, path):
        return self.service._project(self.room_id).metadata_for_paths([path])

    def shared_text(self, path):
        # Read from inside a call's handler while another result is landing, the shared
        # copy may say the file is unavailable for that moment: not there yet, to a condition.
        try:
            files = self.service._project(self.room_id).files_for_paths([path])
        except ProjectWorkspaceError:
            return None
        return files[0]["content"] if files else None

    async def until(self, condition, what):
        for _ in range(1000):
            if condition():
                return
            await asyncio.sleep(0.01)
        self.fail(what)

    def finished_work(self, task_id):
        """Whether a work call for this task has ended, whatever its outcome."""
        return any(job["status"] not in {"queued", "working"} for job in self.service.store.snapshot(self.room_id)["jobs"]
                   if job["id"] in self.work_job_ids(task_id))

    def work_job_ids(self, task_id):
        events = self.service.store.snapshot(self.room_id)["events"]
        return {event["job_id"] for event in events if event["kind"] == "job_created"
                and event["job_kind"] == "team_work" and f"Task {task_id}:" in event["text"]}

    def work_by(self, writes, *, wait=None):
        """A handler whose work calls write `writes[task_id]` ({path: text, or a callable on the file}).

        wait[task_id] is a condition the call waits for before it replies. self.notes collects
        (task id, the note the task came back with) for every work call."""
        base, self.notes = self.fake.handler, []

        async def handler(agent, context, cwd):
            member, phase, task = context["self"], context["job"]["job_phase"], context["task"]
            if phase != "work":
                return await base(agent, context, cwd)
            self.works.append((member, task["id"]))
            self.notes.append((task["id"], task.get("help_result")))
            for path, value in writes[task["id"]].items():
                target = cwd / path
                target.parent.mkdir(parents=True, exist_ok=True)
                if callable(value):
                    value(target)
                else:
                    target.write_text(value)
            condition = (wait or {}).get(task["id"])
            if condition is not None:
                await self.until(condition, f"{task['id']} waited past its condition")
            return pool.native_reply(context, [{"type": "complete", "task_id": task["id"], "result": "Written."}])
        return handler

    def at_work(self, task_id):
        return lambda: any(worked == task_id for _, worked in self.works)

    def assert_nobody_cut_off(self, state):
        self.assertEqual(self.kinds(state, "objective_stopped"), [], state["team"])
        self.assertNotIn("invoke_interrupted", [job["error"] for job in state["jobs"]])
        self.assertEqual(state["current_run"]["number"], 1, "no new run was started")
        self.assertEqual(self.kinds(state, "run_started"), [])

    async def test_a_result_whose_files_the_shared_copy_already_holds_lands_the_rest_and_nobody_is_cut_off(self):
        # The reported case. T1 and T2 write the same bytes to one new file and to one existing
        # file; T1 lands first, while T2 and T3 are still at work. Catches T2's result being
        # published against the version it started from with its stale previous versions: the
        # publish refused it (project_file_conflict) after an empty merge record, the objective
        # stopped and T3's call was cut off (invoke_interrupted).
        same = {"shared.py": "VALUE = 7\n", "notes.md": "Notes both partners agreed on.\n"}
        self.plan = [plan("T1", paths=["shared.py", "notes.md", "T1.py"]),
                     plan("T2", paths=["shared.py", "notes.md", "T2.py"]), plan("T3")]
        # T2 replies once T1 has landed and T3 is at work.
        t1_landed = lambda: self.shared_text("shared.py") == "VALUE = 7\n" and self.at_work("T3")()
        self.fake.handler = self.work_by(
            {"T1": {**same, "T1.py": "# T1 by claude\n"},
             "T2": {**same, "T2.py": "# T2 by codex\n"},
             "T3": {"T3.py": "# T3 by third\n"}},
            wait={"T2": t1_landed, "T3": lambda: self.finished_work("T2")})
        await self.create(["claude", "codex", "third"])
        await self.settle()
        state = await self.state()
        self.assertEqual(self.workers(), {"T1": "claude", "T2": "codex", "T3": "third"})
        self.assert_nobody_cut_off(state)
        self.assertEqual([job["error"] for job in state["jobs"] if job["error"]], [])
        self.assertEqual(self.work_jobs(state, "T2"), [("completed", None)])
        self.assertEqual(self.work_jobs(state, "T3"), [("completed", None)], "the call running beside it finished")
        merges = self.kinds(state, "native_results_merged")
        self.assertEqual([(event["task_id"], event["merged"], event["conflicts"]) for event in merges], [("T2", [], [])])
        # T1's publication of the shared files stands as it was; T2 adds only its own file.
        self.assertEqual([(file["path"], file["owner"]) for file in self.shared("shared.py") + self.shared("notes.md")],
                         [("shared.py", "claude"), ("notes.md", "claude")])
        self.assertEqual((self.shared_text("shared.py"), self.shared_text("notes.md"), self.shared_text("T2.py")),
                         ("VALUE = 7\n", "Notes both partners agreed on.\n", "# T2 by codex\n"))
        self.assertEqual(self.shared("T2.py")[0]["owner"], "codex")
        self.assertEqual(sorted(task_id for _, task_id in self.works), ["T1", "T2", "T3"], "every task was worked once")
        self.assertEqual(state["objective"]["status"], "complete", state["team"])

    async def test_a_change_to_a_file_another_partner_only_made_executable_lands_on_the_newer_version(self):
        # T1 only sets main.py's executable bit; T2 changes its text from the same start. The bytes
        # T2 started from are still the shared ones, so nothing conflicts. Catches the publish
        # comparing every version since T2's start entry by entry (owner, mode) instead of landing
        # on the newer version: it refused T2 (project_file_conflict) and the room stopped.
        def make_executable(path):
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        self.plan = [plan("T1", paths=["main.py"]), plan("T2", paths=["main.py", "T2.py"]), plan("T3")]
        t1_landed = lambda: self.shared("main.py")[0]["owner"] == "claude" and self.at_work("T3")()
        self.fake.handler = self.work_by(
            {"T1": {"main.py": make_executable},
             "T2": {"main.py": "VALUE = 2\n", "T2.py": "# T2 by codex\n"},
             "T3": {"T3.py": "# T3 by third\n"}},
            wait={"T2": t1_landed, "T3": lambda: self.finished_work("T2")})
        await self.create(["claude", "codex", "third"])
        await self.settle()
        state = await self.state()
        self.assertEqual(self.workers(), {"T1": "claude", "T2": "codex", "T3": "third"})
        self.assert_nobody_cut_off(state)
        self.assertEqual([job["error"] for job in state["jobs"] if job["error"]], [])
        # The shared copy, written out as a folder: T2's text with T1's executable bit.
        exported = self.root / "exported"
        self.service._project(self.room_id).materialize_snapshot(exported)
        self.assertEqual((exported / "main.py").read_text(), "VALUE = 2\n")
        self.assertTrue(os.stat(exported / "main.py").st_mode & stat.S_IXUSR, "T1's change is kept")
        self.assertEqual(self.shared("main.py")[0]["owner"], "codex")
        self.assertEqual(self.kinds(state, "merge_conflict_handed_back"), [], "it landed at once")
        self.assertEqual(sorted(task_id for _, task_id in self.works), ["T1", "T2", "T3"], "every task was worked once")
        self.assertEqual(state["objective"]["status"], "complete", state["team"])

    async def test_a_publish_refused_for_a_reason_the_merge_did_not_see_goes_back_to_its_partner_alone(self):
        # The last line of defence. Here the merge before T2's publish is skipped once, standing in
        # for a staleness it does not foresee; the publish itself, the hand-back and the next call
        # are real. Catches the refusal stopping the room (objective_stopped project_file_conflict,
        # T3 cut off) instead of going back to T2's partner, whose next call starts merged on the
        # newer version and lands, and catches anything of the refused result landing.
        def make_executable(path):
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        self.plan = [plan("T1", paths=["main.py"]), plan("T2", paths=["main.py", "T2.py"]), plan("T3")]
        t1_landed = lambda: self.shared("main.py")[0]["owner"] == "claude" and self.at_work("T3")()
        handed_back = lambda: bool([event for event in self.service.store.snapshot(self.room_id)["events"]
                                    if event["kind"] == "merge_conflict_handed_back"])
        self.fake.handler = self.work_by(
            {"T1": {"main.py": make_executable},
             "T2": {"main.py": "VALUE = 2\n", "T2.py": "# T2 by codex\n"},
             "T3": {"T3.py": "# T3 by third\n"}},
            wait={"T2": lambda: t1_landed() or handed_back(), "T3": handed_back})
        merge, skipped, shared_then = self.service._merge_newer_shared, [], []

        def skip_once(job, state, collected):
            if not skipped and job["team"]["task_id"] == "T2":
                skipped.append(job["id"])
                return state, [], [], False
            return merge(job, state, collected)
        self.service._merge_newer_shared = skip_once
        await self.create(["claude", "codex", "third"])
        await self.settle()
        state = await self.state()
        self.assertEqual(self.workers(), {"T1": "claude", "T2": "codex", "T3": "third"})
        self.assert_nobody_cut_off(state)
        self.assertEqual([job["error"] for job in state["jobs"] if job["error"]], [])
        self.assertEqual([(event["task_id"], event["paths"], event.get("refused")) for event in self.kinds(state, "merge_conflict_handed_back")],
                         [("T2", ["main.py"], True)])
        self.assertEqual([(event["scope"], event["action"], event["code"]) for event in self.kinds(state, "auto_attempt")],
                         [("task:T2", "conflict_handback", "project_file_conflict")])
        notes = [note for task_id, note in self.notes if task_id == "T2"]
        self.assertEqual(len(notes), 2)
        self.assertIsNone(notes[0])
        self.assertIn("The shared copy refused main.py because it no longer held the version your result started from", notes[1])
        self.assertEqual(self.work_jobs(state, "T2"), [("completed", None), ("completed", None)])
        self.assertEqual(self.work_jobs(state, "T3"), [("completed", None)], "the call running beside it finished")
        exported = self.root / "exported"
        self.service._project(self.room_id).materialize_snapshot(exported)
        self.assertEqual(((exported / "main.py").read_text(), (exported / "T2.py").read_text()), ("VALUE = 2\n", "# T2 by codex\n"))
        self.assertTrue(os.stat(exported / "main.py").st_mode & stat.S_IXUSR, "T1's change is kept")
        self.assertEqual(state["objective"]["status"], "complete", state["team"])

    def conflicting_t2(self, seen, *, resolve):
        """T1 and T2 set main.py's one line to different values; T2 replies once T1 has landed and T3 is at work.

        seen collects what each later T2 call finds: its private main.py and the shared one."""
        def t2(path):
            if path.read_text() == "VALUE = 1\n":
                path.write_text("VALUE = 20\n")
            else:
                seen.append((path.read_text(), self.shared_text("main.py")))
                if resolve:
                    path.write_text("VALUE = 30\n")
        t1_landed = lambda: self.shared_text("main.py") == "VALUE = 10\n" and self.at_work("T3")()
        handed_back = lambda: bool([event for event in self.service.store.snapshot(self.room_id)["events"]
                                    if event["kind"] in {"merge_conflict_handed_back", "task_blocked_on_failure"}])
        self.plan = [plan("T1", paths=["main.py", "T1.py"]), plan("T2", paths=["main.py", "T2.py"]), plan("T3")]
        self.fake.handler = self.work_by(
            {"T1": {"main.py": "VALUE = 10\n", "T1.py": "# T1 by claude\n"},
             "T2": {"main.py": t2, "T2.py": "# T2 by codex\n"},
             "T3": {"T3.py": "# T3 by third\n"}},
            # T2's first reply waits for T1; T3 is still at work when T2 meets the conflict.
            wait={"T2": lambda: t1_landed() if not seen else True, "T3": handed_back})

    async def test_a_real_conflict_goes_back_to_its_partner_alone_and_it_merges_and_completes(self):
        # T1 and T2 change the same line. Catches the conflict stopping the room or cutting off T3,
        # T1's published text being overwritten by T2's, the hand-back not counting as one of the
        # host's tries on T2, and T2 never coming back to its partner with both versions to merge.
        seen = []
        self.conflicting_t2(seen, resolve=True)
        await self.create(["claude", "codex", "third"])
        await self.settle()
        state = await self.state()
        self.assertEqual(self.workers(), {"T1": "claude", "T2": "codex", "T3": "third"})
        self.assert_nobody_cut_off(state)
        self.assertEqual([job["error"] for job in state["jobs"] if job["error"]], [])
        self.assertEqual([(event["task_id"], event["owner"], event["paths"]) for event in self.kinds(state, "merge_conflict_handed_back")],
                         [("T2", "codex", ["main.py"])])
        self.assertEqual([(event["scope"], event["action"], event["code"]) for event in self.kinds(state, "auto_attempt")],
                         [("task:T2", "conflict_handback", "merge_conflict")])
        # The second T2 call found both versions between git's markers, and T1's text still shared.
        self.assertEqual(len(seen), 1)
        private, shared = seen[0]
        self.assertIn("<<<<<<< your private copy\nVALUE = 20\n", private)
        self.assertIn(">>>>>>> shared copy (merged first)\n", private)
        self.assertIn("VALUE = 10\n", private)
        self.assertEqual(shared, "VALUE = 10\n", "T1's published text was not overwritten while T2 was handed back")
        self.assertEqual(self.work_jobs(state, "T2"), [("completed", None), ("completed", None)])
        self.assertEqual(self.work_jobs(state, "T3"), [("completed", None)], "the call running beside it finished")
        self.assertEqual((self.shared_text("main.py"), self.shared_text("T1.py"), self.shared_text("T2.py")),
                         ("VALUE = 30\n", "# T1 by claude\n", "# T2 by codex\n"))
        self.assertEqual(sorted(task_id for _, task_id in self.works), ["T1", "T2", "T2", "T3"])
        self.assertEqual(state["objective"]["status"], "complete", state["team"])

    async def test_a_conflict_after_the_hosts_tries_are_spent_holds_that_task_alone_for_the_user(self):
        # The host already tried T2 as often as it may on its own (stop_policy.TASK_AUTO_ATTEMPTS:
        # six earlier hand-backs, recorded as the host records them). Catches a conflict going back
        # to its partner for ever, and catches it stopping the room instead: T3 must finish, T1 must
        # stay accepted with its text, and T2 alone waits for the user with its merged work kept.
        seen = []
        self.conflicting_t2(seen, resolve=True)
        team = self.service.store._team
        original = team._hand_back_merge_conflicts

        def after_six_tries(db, job, context, conflicts):
            team.note_task_attempts(db, job["room_id"], ["T2"] * 6, "conflict_handback", "merge_conflict")
            team._hand_back_merge_conflicts = original
            return original(db, job, context, conflicts)
        team._hand_back_merge_conflicts = after_six_tries
        await self.create(["claude", "codex", "third"])
        await self.settle()
        state = await self.state()
        self.assertEqual(self.workers(), {"T1": "claude", "T2": "codex", "T3": "third"})
        self.assertEqual(self.kinds(state, "merge_conflict_handed_back"), [], "not handed back a seventh time")
        held = self.kinds(state, "task_blocked_on_failure")
        self.assertEqual([(event["task_id"], event["provider"], event["code"]) for event in held],
                         [("T2", "codex", "project_file_conflict")])
        self.assertNotIn("invoke_interrupted", [job["error"] for job in state["jobs"]])
        self.assertEqual(self.work_jobs(state, "T3"), [("completed", None)], "the call running beside it finished")
        self.assertEqual(self.work_jobs(state, "T2"), [("completed", None)], "no further call for T2")
        self.assertEqual(seen, [])
        self.assertEqual({task["id"]: (task["status"], task["blocked_reason"]) for task in state["team"]["tasks"]},
                         {"T1": ("accepted", None), "T2": ("blocked", "project_file_conflict"), "T3": ("accepted", None)})
        self.assertEqual((self.shared_text("main.py"), self.shared("T2.py")), ("VALUE = 10\n", []),
                         "nothing of T2 landed and T1's text stands")
        # Codex's private copy still holds its work, merged with T1's between git's markers.
        private = self.service.store.native_workspace(self.room_id, "codex")
        self.assertEqual([item["path"] for item in private["conflicts"]], ["main.py"])
        text = (Path(private["project"]) / "main.py").read_text()
        self.assertIn("VALUE = 20\n", text)
        self.assertIn("VALUE = 10\n", text)
        self.assertEqual((Path(private["project"]) / "T2.py").read_text(), "# T2 by codex\n")
        self.assertEqual(state["current_run"]["number"], 1, "no new run was started")
        self.assertEqual(self.kinds(state, "objective_stopped"), [])
        self.assertEqual((state["objective"]["status"], state["room"]["status"]), ("needs_user", "needs_user"))
        self.assertEqual(self.kinds(state, "task_blocks_resumed"), [], "the host does not reopen it by itself")


    async def test_a_malformed_reply_is_not_blamed_for_files_an_earlier_call_left_in_its_partners_tree(self):
        # Codex's tree already holds a file no task lists when its T2 call begins (an earlier call
        # left it, as calls cut off by a stop left hundreds), and the call does not touch it. The
        # call's first reply names a task that does not exist. Catches that file being counted as
        # the call's unconfirmed side effect (native_side_effects_unconfirmed): the whole room
        # stopped, T3 was cut off, and every later malformed reply of that partner did it again.
        self.plan = [plan("T1"), plan("T2"), plan("T3")]
        base, t2_calls = self.fake.handler, []

        async def handler(agent, context, cwd):
            member, phase, task = context["self"], context["job"]["job_phase"], context["task"]
            if phase == "plan" and member == "codex":
                (cwd / "drafts").mkdir(exist_ok=True)
                (cwd / "drafts" / "left.txt").write_text("Left by an earlier call.\n")
            if phase != "work" or task["id"] not in {"T2", "T3"}:
                return await base(agent, context, cwd)
            self.works.append((member, task["id"]))
            if task["id"] == "T3":
                await self.until(lambda: len(t2_calls) == 2, "T2 was never asked to correct its reply")
                (cwd / "T3.py").write_text("# T3 by third\n")
                return pool.native_reply(context, [{"type": "complete", "task_id": "T3", "result": "Written."}])
            t2_calls.append((cwd / "drafts" / "left.txt").read_text())
            (cwd / "T2.py").write_text("# T2 by codex\n")
            if len(t2_calls) == 1:
                await self.until(self.at_work("T3"), "T3 never started")
                return pool.native_reply(context, [{"type": "complete", "task_id": "T9", "result": "Written."}])
            return pool.native_reply(context, [{"type": "complete", "task_id": "T2", "result": "Written."}])
        self.fake.handler = handler
        await self.create(["claude", "codex", "third"])
        await self.settle()
        state = await self.state()
        tidy = [task for task in state["team"]["tasks"] if task["title"] == PRIVATE_TIDY_TITLE]
        self.assertEqual(self.workers(), {"T1": "claude", "T2": "codex", "T3": "third", tidy[0]["id"]: "codex"})
        self.assert_nobody_cut_off(state)
        self.assertEqual(t2_calls, ["Left by an earlier call.\n", "Left by an earlier call.\n"])
        self.assertEqual(len(self.kinds(state, "format_correction_queued")), 1)
        self.assertNotIn("native_side_effects_unconfirmed", [job["error"] for job in state["jobs"]])
        self.assertEqual(self.work_jobs(state, "T3"), [("completed", None)], "the call running beside it finished")
        self.assertEqual({task["id"]: (task["status"], task["write_paths"]) for task in state["team"]["tasks"]},
                         {"T1": ("accepted", ["T1.py"]), "T2": ("accepted", ["T2.py"]), "T3": ("accepted", ["T3.py"]),
                          tidy[0]["id"]: ("accepted", ["drafts/left.txt"])})
        self.assertEqual(self.shared_text("T2.py"), "# T2 by codex\n")
        # The left file is neither published with T2 nor dropped: its owner settles it in a task of its
        # own for files outside every task, keeps it here, and that task's review publishes it.
        self.assertEqual(tidy[0]["owner"], "codex")
        self.assertEqual([(file["owner"], file["content"]) for file in self.service._project(self.room_id).files_for_paths(["drafts/left.txt"])],
                         [("codex", "Left by an earlier call.\n")])
        private = self.service.store.native_workspace(self.room_id, "codex")
        self.assertEqual((Path(private["project"]) / "drafts" / "left.txt").read_text(), "Left by an earlier call.\n")
        self.assertEqual(state["objective"]["status"], "complete", state["team"])

    async def test_a_refused_reply_is_held_back_alone_though_its_partners_tree_holds_an_earlier_calls_file(self):
        # As above, but the reply is refused for a reason no correction fixes (team_scope_conflict,
        # raised as the host's own check raises it). Catches the file an earlier call left being
        # counted against the refused call: its task was then not held back alone, the whole room
        # stopped and claude's call on T1 was cut off.
        self.plan = [plan("T1"), plan("T2")]
        base, refused = self.fake.handler, []

        async def handler(agent, context, cwd):
            if context["job"]["job_phase"] == "plan" and context["self"] == "codex":
                (cwd / "drafts").mkdir(exist_ok=True)
                (cwd / "drafts" / "left.txt").write_text("Left by an earlier call.\n")
            return await base(agent, context, cwd)
        self.fake.handler = handler
        validate = self.service._validate_team_result

        def refuse_t2_once(job, parsed):
            if job["team"]["job_phase"] == "work" and job["team"]["task_id"] == "T2" and not refused:
                refused.append(job["id"])
                raise RoomError("team_scope_conflict")
            return validate(job, parsed)
        self.service._validate_team_result = refuse_t2_once

        async def until_t2_blocked():
            return (await self.statuses()).get("T2") == "blocked"
        self.holds["T1"] = until_t2_blocked
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual(self.workers(), {"T1": "claude", "T2": "codex"})
        self.assertEqual(len(refused), 1)
        self.assertEqual(self.kinds(state, "objective_stopped"), [])
        self.assertEqual([(event["task_id"], event["code"]) for event in self.kinds(state, "task_blocked_on_failure")],
                         [("T2", "team_scope_conflict")])
        self.assertEqual(self.work_jobs(state, "T1"), [("completed", None)], "the other call was not cut off")
        self.assertEqual(self.shared("drafts/left.txt"), [])
        private = self.service.store.native_workspace(self.room_id, "codex")
        self.assertEqual((Path(private["project"]) / "drafts" / "left.txt").read_text(), "Left by an earlier call.\n")

    async def another_task_meets_the_conflict(self, about_main):
        """T2 is handed back a conflict in main.py, and its partner works T4 first, in the same private copy.

        about_main(path) is what that T4 call does about main.py; its reply names main.py in
        resolved_conflicts. The next T2 call combines both versions if the markers are still
        there, and names main.py again either way."""
        self.plan = [plan("T1", paths=["main.py", "T1.py"]), plan("T4", dependencies=["T3"]),
                     plan("T2", paths=["main.py", "T2.py"]), plan("T3")]
        base, seen = self.fake.handler, {"open": [], "T2": []}

        async def handler(agent, context, cwd):
            member, phase, task = context["self"], context["job"]["job_phase"], context["task"]
            if phase != "work":
                return await base(agent, context, cwd)
            self.works.append((member, task["id"]))
            resolved = []
            if task["id"] == "T1":
                (cwd / "main.py").write_text("VALUE = 10\n")
            elif task["id"] == "T3":
                # Still at work when T4 replies: a stop would cut it off.
                await self.until(lambda: self.finished_work("T4"), "T4 never ended")
            elif task["id"] == "T4":
                seen["open"] = [item["path"] for item in context["native_workspace"]["conflicts"]]
                about_main(cwd / "main.py")
                resolved = ["main.py"]
            elif not self.at_work("T4")():
                await self.until(lambda: self.shared_text("main.py") == "VALUE = 10\n" and self.at_work("T3")(),
                                 "T1 never landed")
                (cwd / "main.py").write_text("VALUE = 20\n")
            else:
                text = (cwd / "main.py").read_text()
                seen["T2"].append(text)
                if "<<<<<<<" in text:
                    (cwd / "main.py").write_text("VALUE = 30\n")
                resolved = ["main.py"]
            (cwd / f"{task['id']}.py").write_text(f"# {task['id']}\n")
            return pool.native_reply(context, [{"type": "complete", "task_id": task["id"], "result": "Written."}],
                                     resolved=resolved)
        self.fake.handler = handler
        team = self.service.store._team
        original = team._hand_back_merge_conflicts

        def then_t4_first(db, job, context, conflicts):
            original(db, job, context, conflicts)
            db.execute("UPDATE shared_tasks SET owner=?,status='assigned',dependencies_json='[]' "
                       "WHERE room_id=? AND id='T4' AND status='open'", (job["provider"], job["room_id"]))
        team._hand_back_merge_conflicts = then_t4_first
        await self.create(["claude", "codex", "third"])
        await self.settle()
        state = await self.state()
        self.assertEqual(self.workers(), {"T1": "claude", "T4": "codex", "T2": "codex", "T3": "third"})
        self.assertEqual([task_id for member, task_id in self.works if member == "codex"], ["T2", "T4", "T2"])
        self.assertEqual(seen["open"], ["main.py"], "T4's call was shown T2's open conflict")
        self.assert_nobody_cut_off(state)
        self.assertEqual([job["error"] for job in state["jobs"] if job["error"]], [])
        self.assertEqual({task["id"]: task["status"] for task in state["team"]["tasks"]},
                         {"T1": "accepted", "T2": "accepted", "T3": "accepted", "T4": "accepted"})
        self.assertEqual([self.shared_text(f"{name}.py") for name in ("T1", "T2", "T3", "T4")],
                         ["# T1\n", "# T2\n", "# T3\n", "# T4\n"])
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        return seen

    async def test_a_conflict_of_another_task_settled_on_the_way_lands_and_stops_nobody(self):
        # The prompt asks a partner to settle any conflict its private copy holds. Catches a reply
        # that did, and said so, being refused as reaching outside its task (team_scope_conflict),
        # which stopped the room and cut off the call beside it; the settled text being lost; and
        # the other task's own reply being refused for naming a conflict that is already closed.
        seen = await self.another_task_meets_the_conflict(lambda path: path.write_text("VALUE = 30\n"))
        self.assertEqual(seen["T2"], ["VALUE = 30\n"], "T2 found it settled")
        self.assertEqual(self.shared_text("main.py"), "VALUE = 30\n")

    async def test_a_conflict_of_another_task_only_named_stays_with_that_task(self):
        # T4 says it settled main.py but left git's markers in it. Catches the note alone closing the
        # conflict or publishing the marker text, and catches the reply being refused for it.
        seen = await self.another_task_meets_the_conflict(lambda path: None)
        self.assertEqual(len(seen["T2"]), 1)
        self.assertIn("<<<<<<< your private copy\nVALUE = 20\n", seen["T2"][0])
        self.assertEqual(self.shared_text("main.py"), "VALUE = 30\n")
        project = self.service._project(self.room_id)
        for revision in range(1, project.metadata_snapshot()["revision"] + 1):
            if "main.py" in {file["path"] for file in project.metadata_snapshot(revision)["files"]}:
                self.assertNotIn("<<<<<<<", project.files_for_paths(["main.py"], revision=revision)[0]["content"])

if __name__ == "__main__":
    import unittest
    unittest.main()
