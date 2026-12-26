"""Files a partner's private copy holds outside every task go back to that partner.

A call cut off by a stop, or whose outcome nobody could confirm, leaves what it
wrote in its partner's private copy. Every later call of that partner found
those files already there and left them alone, so nothing ever published or
removed them: one real room piled up hundreds per partner over fifteen
restarts while its page asked the user to settle them one by one. Now the
host gives that partner a task of its own to decide each file; what it keeps
is published with that task's result through the ordinary import, merge and
review, what it does not need it removes.

Fictional project and partners on real SQLite, real private trees, real merges
and the real job loop; only the native transport is synthetic. The first case
gets its stray file the way the real room did, from a call whose outcome was
unconfirmed and a restart. The others have an earlier call of the partner (its
planning call) leave the files, which keeps the cases short; nothing between
that call and the host's own handling is replaced.
"""
import asyncio
import inspect
import json
from pathlib import Path
from uuid import uuid4

from local_agent_coordinator import room_prompts
from local_agent_coordinator.room_service import RoomError
from local_agent_coordinator.team_store import PRIVATE_TIDY_TITLE
import test_account_refusal as refusal
import test_kept_scene_recovery as kept
import test_parallel_sessions as parallel
import test_publish_conflict_holds_task as conflicts
import test_task_pool as pool
from test_native_room_service import native_reply

plan = pool.plan


def is_tidy(context):
    return context["job"]["job_phase"] == "work" and (context.get("task") or {}).get("title") == PRIVATE_TIDY_TITLE


def kinds(state, kind):
    return [event for event in state["events"] if event["kind"] == kind]


class Tidying:
    """What the cases share: a partner's tidy calls answered by `decide`, and what they were told."""

    def tidy_by(self, decide=None, *, before=None):
        """Wrap the handler: a tidy call waits for `before` (an async condition), applies
        decide(cwd, context) to its private tree, and completes its task."""
        base, self.tidy_calls = self.fake.handler, []

        async def handler(agent, context, cwd):
            if not is_tidy(context):
                result = base(agent, context, cwd)
                return await result if inspect.isawaitable(result) else result
            call = next(call for call in reversed(self.fake.calls) if call["context"]["job"]["id"] == context["job"]["id"])
            self.tidy_calls.append({"member": self.caller(context), "context": context, "prompt": call["prompt"]})
            if before is not None:
                for _ in range(1000):
                    if await before():
                        break
                    await asyncio.sleep(0.01)
                else:
                    self.fail("the tidy call waited past its condition")
            if decide is not None:
                decide(cwd, context)
            return native_reply(context, [{"type": "complete", "task_id": context["task"]["id"],
                                           "result": "Kept what belongs to the goal, removed the rest."}])
        self.fake.handler = handler

    def caller(self, context):
        """The identity whose call this is; a prompt names a parallel session by its partner."""
        with self.service.store._connection() as db:
            return db.execute("SELECT provider FROM jobs WHERE id=?", (context["job"]["id"],)).fetchone()[0]

    def leave_in_plan(self, member, files):
        """`member`'s planning call writes `files` ({path: text or bytes}) and never publishes them."""
        base = self.fake.handler

        async def handler(agent, context, cwd):
            if context["job"]["job_phase"] == "plan" and context["self"] == member:
                for path, value in files.items():
                    target = cwd / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    (target.write_bytes if isinstance(value, bytes) else target.write_text)(value)
            result = base(agent, context, cwd)
            return await result if inspect.isawaitable(result) else result
        self.fake.handler = handler

    @staticmethod
    def tidy_tasks(state):
        return [task for task in state["team"]["tasks"] if task["title"] == PRIVATE_TIDY_TITLE]

    @staticmethod
    def scheduled(state):
        return [(event["provider"], event["paths"]) for event in kinds(state, "private_tidy_scheduled")]

    def private(self, room_id, provider, path):
        target = Path(self.service.store.native_workspace(room_id, provider)["project"]) / path
        return target.read_bytes() if target.exists() else None

    def retire_at_work(self, member):
        """`member` finds its quota gone when its first work call is about to start; returns
        the set of partners out of quota, which a case empties to let it back."""
        out = {member}

        async def guard(members):
            if out & set(members) and self.room_id is not None and (await self.state())["team"]["phase"] == "working":
                raise RoomError("agent_quota_exhausted")
        self.service._guard_availability = guard
        return out

    async def until_handed_over(self):
        return bool(self.scheduled(await self.state()))


class UnconfirmedStopLeftovers(Tidying, kept.KeptSceneRecoveryTests):
    # Only the case below; the kept-scene cases run in their own module.
    locals().update({name: None for name in dir(kept.KeptSceneRecoveryTests) if name.startswith("test_")})

    async def test_a_note_an_unconfirmed_call_left_outside_its_task_goes_to_its_partner_and_is_published(self):
        # The reported dead end. A work call writes its task's file and a note outside every task,
        # then ends with an outcome nobody can confirm; the host restarts on its own and the partner
        # finishes the task. Catches the note staying in that partner's private copy for good: no
        # task was ever given for it, it was never published, and every restart listed it again.
        room = await self.start()
        stopped = await self.service.read_room(room)
        self.assertEqual(stopped["team"]["stop_reason"], "native_side_effects_unconfirmed")
        owner = next(agent for phase, agent, *_ in self.seen if phase == "work")
        self.tidy_by()
        await self.recover(room)
        await self.settle()
        final = await self.service.read_room(room)
        self.assertEqual(final["objective"]["status"], "complete", final["team"])
        self.assertEqual(self.scheduled(final), [(owner, ["scratch.txt"])])
        self.assertEqual([(task["owner"], task["status"], task["write_paths"]) for task in self.tidy_tasks(final)],
                         [(owner, "accepted", ["scratch.txt"])])
        self.assertEqual([call["member"] for call in self.tidy_calls], [owner])
        self.assertEqual([(file["content"], file["owner"]) for file in self.service._project(room).files_for_paths(["scratch.txt"])],
                         [("A note the ended call left outside its task.\n", owner)])
        # Nothing is left for the page to list.
        self.assertEqual(self.service.store.native_workspace(room, owner)["blocked"], [])
        shown = next(workspace for workspace in final["native_workspaces"] if workspace["provider"] == owner)
        self.assertEqual((shown["blocked"], shown.get("tidy")), ([], None))


class UnconfirmedStopManyLeftovers(Tidying, kept.KeptSceneRecoveryTests):
    locals().update({name: None for name in dir(kept.KeptSceneRecoveryTests) if name.startswith("test_")})

    def handler(self, agent, context, cwd):
        # The call that ends unconfirmed also leaves 25 notes, as real calls left dozens.
        if context["job"]["job_phase"] == "work" and self.failing and not context.get("native_partial_inspection"):
            (cwd / "scratch").mkdir(exist_ok=True)
            for index in range(25):
                (cwd / "scratch" / f"note_{index:02d}.txt").write_text(f"Note {index}.\n")
        return super().handler(agent, context, cwd)

    async def test_after_a_restart_each_call_is_told_how_many_files_and_only_the_first_names(self):
        # Catches every call of the restarted run carrying the whole list of files outside every task
        # (304, 95 and 217 paths per partner in the real room, in every prompt), and the files being
        # left there anyway: they reach the partner's own task and are published.
        room = await self.start()
        owner = next(agent for phase, agent, *_ in self.seen if phase == "work")
        self.tidy_by()
        before = len(self.fake.calls)
        await self.recover(room)
        await self.settle()
        final = await self.service.read_room(room)
        self.assertEqual(final["objective"]["status"], "complete", final["team"])
        expected = sorted(["scratch.txt"] + [f"scratch/note_{index:02d}.txt" for index in range(25)])
        abandoned = kinds(final, "native_unconfirmed_calls_abandoned")
        self.assertEqual([event["unowned_private_changes"] for event in abandoned], [[{"provider": owner, "paths": expected}]],
                         "the stored record keeps the whole list")
        told = [call["context"]["objective"]["continuation"]["previous_stop"]["unowned_private_changes"]
                for call in self.fake.calls[before:]
                if ((call["context"].get("objective") or {}).get("continuation") or {}).get("previous_stop")]
        self.assertTrue(told)
        self.assertTrue(all(item == [{"provider": owner, "paths": expected[:20], "count": 26}] for item in told), told[0])
        self.assertEqual(self.scheduled(final), [(owner, expected)])
        published = self.service._project(room).metadata_for_paths(expected)
        self.assertEqual((len(published), {file["owner"] for file in published}), (26, {owner}))


class StrandedPrivateFiles(Tidying, conflicts.PublishConflictHoldsTask):
    # Only the cases below; the other cases run in their own modules.
    locals().update({name: None for name in dir(conflicts.PublishConflictHoldsTask) if name.startswith("test_")})

    LEFT = {"drafts/outline.md": "An outline an earlier call wrote.\n", "drafts/todo.txt": "Things to check.\n",
            "tools/probe.py": "print('probe')\n"}

    async def test_a_backlog_goes_once_to_its_own_partner_and_what_it_keeps_lands_with_the_result(self):
        # Catches the files staying in codex's private copy for good (no task, never published), the
        # task going to a partner other than the one whose copy holds them, and a second task for
        # the same files. What codex keeps is published with its task, as its own, after review.
        self.plan = [plan("T1"), plan("T2")]
        self.leave_in_plan("codex", self.LEFT)
        self.tidy_by()
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assert_nobody_cut_off(state)
        self.assertEqual(self.scheduled(state), [("codex", ["drafts/outline.md", "drafts/todo.txt", "tools/probe.py"])])
        self.assertEqual([(task["owner"], task["status"], sorted(task["write_paths"])) for task in self.tidy_tasks(state)],
                         [("codex", "accepted", ["drafts/outline.md", "drafts/todo.txt", "tools/probe.py"])])
        self.assertEqual([call["member"] for call in self.tidy_calls], ["codex"])
        for path, text in self.LEFT.items():
            self.assertEqual([(file["content"], file["owner"]) for file in self.service._project(self.room_id).files_for_paths([path])],
                             [(text, "codex")], path)
        self.assertEqual((self.tidy_tasks(state)[0]["reviewer"], self.tidy_tasks(state)[0]["review_kind"]),
                         ("claude", "independent_review"), "another partner reviewed what was kept")
        self.assertEqual(self.service.store.native_workspace(self.room_id, "codex")["blocked"], [])
        # What the call was told: counts and folders, the complete list in a file beside its copy.
        told = self.tidy_calls[0]["context"]["private_tidy"]
        listing = Path(told.pop("list_file"))
        self.assertEqual(told, {"count": 3, "new": 3, "changed": 0, "deleted": 0,
                                "folders": [{"folder": "drafts", "files": 2}, {"folder": "tools", "files": 1}],
                                "some_files": ["drafts/outline.md", "drafts/todo.txt", "tools/probe.py"]})
        self.assertEqual(listing.read_text(), "new\tdrafts/outline.md\nnew\tdrafts/todo.txt\nnew\ttools/probe.py\n")
        self.assertIn(room_prompts.PRIVATE_TIDY_INSTRUCTION, self.tidy_calls[0]["prompt"])
        self.assertNotIn("private_tidy", json.dumps([call["context"] for call in self.fake.calls
                                                      if call["context"]["job"]["job_phase"] == "work"
                                                      and not is_tidy(call["context"])]))

    async def test_files_the_partner_removes_are_gone_and_are_not_handed_over_again(self):
        # Codex keeps the helper script and deletes the drafts it no longer needs. Catches a deleted file
        # being published as something, a kept one not landing, and the host handing the same files over
        # again once the task is done.
        self.plan = [plan("T1"), plan("T2")]
        self.leave_in_plan("codex", self.LEFT)

        def keep_the_script(cwd, context):
            for line in Path(context["private_tidy"]["list_file"]).read_text().splitlines():
                _, path = line.split("\t")[:2]
                if path.startswith("drafts/"):
                    (cwd / path).unlink()
        self.tidy_by(keep_the_script)
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assertEqual(len(self.scheduled(state)), 1)
        self.assertEqual([(task["status"], task["write_paths"]) for task in self.tidy_tasks(state)], [("accepted", ["tools/probe.py"])])
        self.assertEqual((self.shared("drafts/outline.md"), self.shared("drafts/todo.txt")), ([], []))
        self.assertEqual(self.shared_text("tools/probe.py"), "print('probe')\n")
        self.assertEqual((self.private(self.room_id, "codex", "drafts/outline.md"), self.private(self.room_id, "codex", "drafts/todo.txt")),
                         (None, None))
        self.assertEqual(self.service.store.native_workspace(self.room_id, "codex")["blocked"], [])
        # Looking again finds nothing to hand over.
        self.assertEqual(self.service._stranded_private_changes(self.room_id, "codex"), [])

    async def test_a_tidy_task_that_keeps_failing_waits_alone_for_the_user_and_the_rest_finishes(self):
        # Every tidy call of codex ends with an error. Catches the host trying it for ever, handing the
        # files over again in a new task once it waits, and the failure stopping the room: claude's call
        # on T1, running the whole time, must finish and be accepted, and only the tidy task waits for
        # the user.
        self.plan = [plan("T1"), plan("T2")]
        self.leave_in_plan("codex", self.LEFT)
        self.tidy_by()
        inner, failed = self.service.native_invoke, []

        async def invoke(agent, prompt, cwd, **options):
            result = await inner(agent, prompt, cwd, **options)
            if not is_tidy(json.loads(prompt.split("CONTEXT DATA:\n", 1)[1])):
                return result
            failed.append(cwd)
            return {**result, "status": "failed", "failure_code": "cli_nonzero_exit", "text": ""}
        self.service.native_invoke = invoke

        looked = []

        async def until_tidy_blocked_and_looked_again():
            # Once it waits, codex is free while the room still runs: the host looks at its copy again.
            if not any(task["status"] == "blocked" for task in self.tidy_tasks(await self.state())):
                return False
            if not looked:
                looked.append(await self.service._tidy_private_changes(self.room_id, "codex"))
            return True
        self.holds["T1"] = until_tidy_blocked_and_looked_again
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual(self.workers(), {"T1": "claude", "T2": "codex"})
        # Two tries again after the first failure (native_outcome.CONFINED_CALL_LIMIT), then it waits.
        self.assertEqual(len(failed), 3)
        self.assertEqual([event["task_id"] for event in self.kinds(state, "task_blocked_on_failure")], [self.tidy_tasks(state)[0]["id"]])
        self.assertEqual(looked, [False])
        self.assertEqual(len(self.scheduled(state)), 1, "the same files were not handed over again")
        tidy = self.tidy_tasks(state)[0]
        self.assertEqual({task["id"]: task["status"] for task in state["team"]["tasks"]},
                         {"T1": "accepted", "T2": "accepted", tidy["id"]: "blocked"})
        self.assertEqual(self.work_jobs(state, "T1"), [("completed", None)], "the call running beside it finished")
        self.assertEqual(self.kinds(state, "objective_stopped"), [])
        self.assertEqual((state["objective"]["status"], state["room"]["status"]), ("needs_user", "needs_user"))
        # The files stay where they were, unpublished, for the user or a later look.
        for path, text in self.LEFT.items():
            self.assertEqual((self.shared(path), self.private(self.room_id, "codex", path)), ([], text.encode()), path)
        shown = next(workspace for workspace in state["native_workspaces"] if workspace["provider"] == "codex")
        self.assertEqual(shown["tidy"], {"task_id": tidy["id"], "status": "blocked"})

    async def test_files_whose_task_the_user_withdrew_are_not_handed_over_again_in_that_round(self):
        # Codex's tidy task waits for the user, who takes it out of the round. Catches the host handing
        # the very same files to codex again at once (the user just said no), and the round's end then
        # waiting for them: the goal completes and the files stay in codex's copy, unpublished.
        self.plan = [plan("T1"), plan("T2")]
        self.leave_in_plan("codex", self.LEFT)
        self.tidy_by()
        inner = self.service.native_invoke

        async def invoke(agent, prompt, cwd, **options):
            result = await inner(agent, prompt, cwd, **options)
            if not is_tidy(json.loads(prompt.split("CONTEXT DATA:\n", 1)[1])):
                return result
            return {**result, "status": "failed", "failure_code": "cli_nonzero_exit", "text": ""}
        self.service.native_invoke = invoke
        looked = []

        async def withdraw_then_look():
            state = await self.state()
            waiting = [task for task in self.tidy_tasks(state) if task["status"] == "blocked"]
            if not waiting and not looked:
                return False
            if not looked:
                await self.service.withdraw_task(self.room_id, str(uuid4()), run_id=state["current_run"]["id"],
                                                 task_id=waiting[0]["id"])
                looked.append(await self.service._tidy_private_changes(self.room_id, "codex"))
            return True
        self.holds["T1"] = withdraw_then_look
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual(looked, [False])
        self.assertEqual(len(self.scheduled(state)), 1)
        self.assertEqual([task["status"] for task in self.tidy_tasks(state)], ["withdrawn"])
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        for path, text in self.LEFT.items():
            self.assertEqual((self.shared(path), self.private(self.room_id, "codex", path)), ([], text.encode()), path)

    async def test_a_partner_in_the_middle_of_a_call_is_handed_its_files_only_once_it_is_free(self):
        # Catches a tidy task queued behind, or beside, the call codex is running: the host looks at
        # codex's copy while that call runs (as it would on any wake) and must leave it alone.
        self.plan = [plan("T1"), plan("T2")]
        self.leave_in_plan("codex", self.LEFT)
        self.tidy_by()
        looked = []

        async def look_while_working():
            if not looked:
                looked.append(await self.service._tidy_private_changes(self.room_id, "codex"))
                looked.append(self.scheduled(await self.state()))
            return True
        self.holds["T2"] = look_while_working
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual(looked, [False, []])
        self.assertEqual(self.workers(), {"T1": "claude", "T2": "codex"})
        self.assertEqual([provider for provider, _ in self.scheduled(state)], ["codex"], "handed over once codex was free")
        self.assertEqual(state["objective"]["status"], "complete", state["team"])

    async def test_a_long_list_reaches_the_call_by_folder_and_count_and_whole_in_a_file(self):
        # 300 files in two folders, like the real room's sprites and trial logs. Catches the call's prompt
        # carrying every path (the real list ran to 312 per partner, in every call), and catches the
        # full list going missing: every file is still decided and published.
        files = {f"art/sprites/hero{sprite}/frame_{frame:02d}.png": bytes([137, 80, 78, 71, sprite, frame])
                 for sprite in range(5) for frame in range(40)}
        files.update({f"artifacts/t18-trial/run_{run}/log_{index}.txt": f"run {run} step {index}\n"
                      for run in range(10) for index in range(10)})
        self.plan = [plan("T1"), plan("T2")]
        self.leave_in_plan("codex", files)
        self.tidy_by()
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        told = self.tidy_calls[0]["context"]["private_tidy"]
        self.assertEqual((told["count"], told["new"], told["folders"]),
                         (300, 300, [{"folder": "art/sprites", "files": 200}, {"folder": "artifacts/t18-trial", "files": 100}]))
        self.assertEqual(len(told["some_files"]), 20)
        named = [path for path in files if path in self.tidy_calls[0]["prompt"]]
        self.assertEqual(sorted(named), told["some_files"], "only the few named files are in the prompt")
        self.assertEqual(len(Path(told["list_file"]).read_text().splitlines()), 300)
        published = self.service._project(self.room_id).metadata_for_paths(sorted(files))
        self.assertEqual((len(published), {file["owner"] for file in published}), (300, {"codex"}))

    async def test_a_kept_file_another_partner_changed_meanwhile_is_merged_not_overwritten(self):
        # Codex's earlier call added a line to notes.md and never published it; claude's T1 then publishes
        # its own change to notes.md. Catches codex's kept copy replacing claude's published text, and
        # catches the publish being refused outright: the two changes are merged, as git merges them.
        self.plan = [plan("T1", paths=["notes.md"]), plan("T2")]
        self.fake.handler = self.work_by({"T1": {"notes.md": "Title by claude.\nOriginal notes.\n"},
                                          "T2": {"T2.py": "# T2 by codex\n"}})
        self.leave_in_plan("codex", {"notes.md": "Original notes.\nA line codex added.\n"})

        async def after_t1_landed():
            return self.shared_text("notes.md") == "Title by claude.\nOriginal notes.\n"
        self.tidy_by(before=after_t1_landed)
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assertEqual(self.scheduled(state), [("codex", ["notes.md"])])
        self.assertEqual(self.tidy_calls[0]["context"]["private_tidy"]["changed"], 1)
        self.assertEqual(self.shared_text("notes.md"), "Title by claude.\nOriginal notes.\nA line codex added.\n")
        self.assertEqual([task["status"] for task in self.tidy_tasks(state)], ["accepted"])

    async def test_a_malformed_reply_beside_its_own_new_files_is_corrected_alone_and_publishes_them(self):
        # As the real calls did (11 and 4 new files): codex's T2 call writes T2.py and, beside its task,
        # a note and a helper script, then sends a reply with a command type the format does not have.
        # Catches those files being taken for an unconfirmed side effect (native_side_effects_unconfirmed):
        # the whole room stopped and third's call on T3 was cut off. Now only T2 is asked to correct its
        # reply; the corrected result publishes the files its own work wrote, and nothing is left for a
        # tidy task.
        self.plan = [plan("T1"), plan("T2"), plan("T3")]
        base, t2_calls = self.fake.handler, []
        own = {"T2.py": "# T2 by codex\n", "notes/t2-check.md": "What T2 checked.\n", "scripts/t2_probe.py": "print('t2')\n"}

        async def handler(agent, context, cwd):
            member, phase, task = context["self"], context["job"]["job_phase"], context["task"]
            if phase != "work" or task["id"] not in {"T2", "T3"}:
                return await base(agent, context, cwd)
            self.works.append((member, task["id"]))
            if task["id"] == "T3":
                await self.until(lambda: len(t2_calls) == 2, "T2 was never asked to correct its reply")
                (cwd / "T3.py").write_text("# T3 by third\n")
                return pool.native_reply(context, [{"type": "complete", "task_id": "T3", "result": "Written."}])
            t2_calls.append({path: (cwd / path).read_text() if (cwd / path).exists() else None for path in own})
            if len(t2_calls) == 1:
                for path, text in own.items():
                    (cwd / path).parent.mkdir(parents=True, exist_ok=True)
                    (cwd / path).write_text(text)
                await self.until(self.at_work("T3"), "T3 never started")
                # A command type the reply format does not have: refused as the reply is read.
                malformed = pool.native_reply(context, [{"type": "complete", "task_id": "T2", "result": "Written."}])
                malformed["commands"][0]["type"] = "done"
                return malformed
            return pool.native_reply(context, [{"type": "complete", "task_id": "T2", "result": "Written, with a note and a probe."}])
        self.fake.handler = handler
        await self.create(["claude", "codex", "third"])
        await self.settle()
        state = await self.state()
        self.assertEqual(self.workers(), {"T1": "claude", "T2": "codex", "T3": "third"})
        self.assert_nobody_cut_off(state)
        self.assertNotIn("native_side_effects_unconfirmed", [job["error"] for job in state["jobs"]])
        self.assertEqual(len(self.kinds(state, "format_correction_queued")), 1)
        self.assertEqual(t2_calls[1], own, "the correction found the files as the first call left them")
        corrected = self.kinds(state, "native_submission_correction")[0]["job_id"]
        correction = next(event["text"] for event in self.kinds(state, "job_created") if event["job_id"] == corrected)
        self.assertIn("Leave the files already changed outside this task's paths exactly as they are now "
                      "(notes/t2-check.md, scripts/t2_probe.py)", correction)
        self.assertEqual(self.work_jobs(state, "T3"), [("completed", None)], "the call running beside it finished")
        t2 = next(task for task in state["team"]["tasks"] if task["id"] == "T2")
        self.assertEqual((t2["status"], sorted(t2["write_paths"])), ("accepted", ["T2.py", "notes/t2-check.md", "scripts/t2_probe.py"]))
        for path, text in own.items():
            self.assertEqual([(file["content"], file["owner"]) for file in self.service._project(self.room_id).files_for_paths([path])],
                             [(text, "codex")], path)
        self.assertEqual(self.scheduled(state), [])
        self.assertEqual(state["objective"]["status"], "complete", state["team"])

    def test_a_restart_tells_every_call_of_a_long_list_only_its_size_and_first_names(self):
        # Catches every call of a restarted run carrying each partner's whole list (304, 95 and 217
        # paths in the real room); a short list is passed on as it was.
        long = [f"art/sprites/s{index:03d}.png" for index in range(304)]
        objective = {"id": "objective", "continuation": {"previous_stop": {"unowned_private_changes": [
            {"provider": "codex", "paths": long}, {"provider": "claude", "paths": ["notes/one.md"]}]}}}
        bounded = room_prompts._bounded_objective(objective)
        self.assertEqual(bounded["continuation"]["previous_stop"]["unowned_private_changes"],
                         [{"provider": "codex", "paths": long[:20], "count": 304}, {"provider": "claude", "paths": ["notes/one.md"]}])
        self.assertEqual(len(objective["continuation"]["previous_stop"]["unowned_private_changes"][0]["paths"]), 304,
                         "the stored record is unchanged")
        short = {"id": "objective", "continuation": {"previous_stop": {"unowned_private_changes": [{"provider": "codex", "paths": ["a.txt"]}]}}}
        self.assertIs(room_prompts._bounded_objective(short), short)

    async def test_a_partner_out_of_quota_hands_files_over_only_with_a_fresh_review(self):
        # Codex plans, then finds its quota gone before work. Nothing is dispatched to that account.
        # Claude may sort its files because a fresh Claude session can independently review the result.
        self.plan = [plan("T1"), plan("T2")]
        self.leave_in_plan("codex", self.LEFT)
        self.tidy_by()
        self.retire_at_work("codex")
        await self.create(["claude", "codex"])
        self.service.store.parallel_limits = lambda: {"claude": 3}
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["retired_partners"]["codex"]["reason"], "agent_quota_exhausted")
        scheduled = self.scheduled(state)
        self.assertEqual(len(scheduled), 1)
        receiver, paths = scheduled[0]
        self.assertEqual((receiver.split("~x")[0], paths),
                         ("claude", ["drafts/outline.md", "drafts/todo.txt", "tools/probe.py"]))
        tidy, = self.tidy_tasks(state)
        self.assertEqual((tidy["owner"], tidy["status"], tidy["review_kind"]), (receiver, "accepted", "clone_review"))
        self.assertNotEqual(tidy["reviewer"], tidy["owner"])
        self.assertEqual([call["member"] for call in self.tidy_calls], [receiver])
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assertEqual(self.private(self.room_id, "codex", "tools/probe.py"), b"print('probe')\n")
        self.assertEqual([(file["content"], file["owner"]) for file in
                          self.service._project(self.room_id).files_for_paths(["tools/probe.py"])],
                         [("print('probe')\n", receiver)])
        self.assertEqual(self.service._stranded_private_changes(self.room_id, "codex"), [])

    async def test_files_a_partner_out_of_quota_left_go_to_another_partners_copy_and_what_it_keeps_is_reviewed(self):
        # The reported dead end: codex's sessions ran out of quota with files their cut-off calls had left in
        # codex's private copy, and nothing would ever look at them unless codex came back. Catches them
        # staying there; reaching a partner without being in that partner's own copy (its call could neither
        # see nor publish them); the call not being told whose they are; and what it keeps landing without
        # another partner's review.
        self.plan = [plan("T1"), plan("T2"), plan("T3")]
        self.leave_in_plan("codex", self.LEFT)
        seen = {}

        def look(cwd, context):
            seen.update({path: (cwd / path).read_text() if (cwd / path).exists() else None for path in self.LEFT})
        self.tidy_by(look)
        self.retire_at_work("codex")
        self.holds["T1"] = self.until_handed_over   # claude stays busy, so third takes them once free
        await self.create(["claude", "codex", "third"])
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assert_nobody_cut_off(state)
        self.assertEqual(state["objective"]["retired_partners"]["codex"]["reason"], "agent_quota_exhausted")
        self.assertEqual([(event["provider"], event["source"], event["paths"]) for event in kinds(state, "private_tidy_scheduled")],
                         [("third", "codex", ["drafts/outline.md", "drafts/todo.txt", "tools/probe.py"])])
        self.assertEqual([call["member"] for call in self.tidy_calls], ["third"])
        self.assertEqual(seen, {"drafts/outline.md": "An outline an earlier call wrote.\n", "drafts/todo.txt": "Things to check.\n",
                                "tools/probe.py": "print('probe')\n"}, "the call found them in its own private copy, as codex left them")
        tidy = self.tidy_tasks(state)[0]
        self.assertEqual((tidy["owner"], tidy["status"], sorted(tidy["write_paths"]), tidy["reviewer"], tidy["review_kind"]),
                         ("third", "accepted", ["drafts/outline.md", "drafts/todo.txt", "tools/probe.py"],
                          "claude", "independent_review"))
        self.assertEqual([(file["path"], file["content"], file["owner"]) for file in self.service._project(self.room_id).files_for_paths(
                             ["drafts/outline.md", "drafts/todo.txt", "tools/probe.py"])],
                         [("drafts/outline.md", "An outline an earlier call wrote.\n", "third"),
                          ("drafts/todo.txt", "Things to check.\n", "third"), ("tools/probe.py", "print('probe')\n", "third")])
        # What the call was told: whose files they are and where, in the same bounded form.
        told = dict(self.tidy_calls[0]["context"]["private_tidy"])
        listing = Path(told.pop("list_file"))
        self.assertEqual(told, {"count": 3, "new": 3, "changed": 0, "deleted": 0,
                                "folders": [{"folder": "drafts", "files": 2}, {"folder": "tools", "files": 1}],
                                "some_files": ["drafts/outline.md", "drafts/todo.txt", "tools/probe.py"],
                                "left_by": {"session": "codex", "partner": "codex", "files": 3}})
        self.assertEqual(listing.read_text(), "new\tdrafts/outline.md\tleft by: codex\nnew\tdrafts/todo.txt\tleft by: codex\n"
                                              "new\ttools/probe.py\tleft by: codex\n")
        self.assertIn(room_prompts.PRIVATE_TIDY_INSTRUCTION + room_prompts.PRIVATE_TIDY_CARRIED_INSTRUCTION,
                      self.tidy_calls[0]["prompt"])
        self.assertEqual(self.service.store.native_workspace(self.room_id, "third")["blocked"], [])
        # Codex's copy is only read: codex is never called again, and nothing there is handed out a second time.
        self.assertEqual(self.private(self.room_id, "codex", "tools/probe.py"), b"print('probe')\n")
        self.assertEqual(self.service._stranded_private_changes(self.room_id, "codex"), [])

    async def test_files_the_taker_removes_are_not_published_and_not_handed_out_again(self):
        # Third takes codex's files, keeps the script and deletes the drafts. Catches a deleted draft being
        # published, and the drafts being handed out again once third's task is done: they are still in
        # codex's copy (codex is never called again), and every later look at it must know they were dealt with.
        self.plan = [plan("T1"), plan("T2"), plan("T3")]
        self.leave_in_plan("codex", self.LEFT)

        def keep_the_script(cwd, context):
            for line in Path(context["private_tidy"]["list_file"]).read_text().splitlines():
                path = line.split("\t")[1]
                if path.startswith("drafts/"):
                    (cwd / path).unlink()
        self.tidy_by(keep_the_script)
        self.retire_at_work("codex")
        self.holds["T1"] = self.until_handed_over
        await self.create(["claude", "codex", "third"])
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assertEqual(self.scheduled(state), [("third", ["drafts/outline.md", "drafts/todo.txt", "tools/probe.py"])])
        self.assertEqual([(task["owner"], task["status"], task["write_paths"]) for task in self.tidy_tasks(state)],
                         [("third", "accepted", ["tools/probe.py"])])
        self.assertEqual((self.shared("drafts/outline.md"), self.shared("drafts/todo.txt")), ([], []))
        self.assertEqual(self.shared_text("tools/probe.py"), "print('probe')\n")
        self.assertEqual((self.private(self.room_id, "third", "drafts/outline.md"), self.private(self.room_id, "third", "drafts/todo.txt")),
                         (None, None))
        self.assertEqual(self.private(self.room_id, "codex", "drafts/outline.md"), b"An outline an earlier call wrote.\n")
        self.assertEqual((self.service._stranded_private_changes(self.room_id, "codex"),
                          self.service._stranded_private_changes(self.room_id, "third")), ([], []))

    async def test_a_second_call_of_the_task_does_not_get_back_what_the_first_removed(self):
        # Claude's review sends third's tidy task back once. Catches the host bringing codex's files into
        # third's copy again at the start of the second call: the drafts the first call removed would be
        # back, and kept or published by a call that never chose to.
        self.plan = [plan("T1"), plan("T2"), plan("T3")]
        self.leave_in_plan("codex", self.LEFT)
        found = []

        def keep_the_script(cwd, context):
            found.append(sorted(path for path in self.LEFT if (cwd / path).exists()))
            for path in ("drafts/outline.md", "drafts/todo.txt"):
                if (cwd / path).exists():
                    (cwd / path).unlink()
        self.tidy_by(keep_the_script)
        base, sent_back = self.fake.handler, []

        async def handler(agent, context, cwd):
            if (context["job"]["job_phase"] == "review" and (context.get("task") or {}).get("title") == PRIVATE_TIDY_TITLE
                    and not sent_back):
                sent_back.append(self.caller(context))
                return native_reply(context, [{"type": "review", "task_id": context["task"]["id"],
                                               "verdict": "changes_requested", "reason": "Say which work the script is for."}])
            return await base(agent, context, cwd)
        self.fake.handler = handler
        self.retire_at_work("codex")
        self.holds["T1"] = self.until_handed_over
        await self.create(["claude", "codex", "third"])
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assertEqual(sent_back, ["claude"])
        self.assertEqual([call["member"] for call in self.tidy_calls], ["third", "third"])
        self.assertEqual(found, [["drafts/outline.md", "drafts/todo.txt", "tools/probe.py"], ["tools/probe.py"]])
        self.assertEqual([(task["owner"], task["status"], task["write_paths"]) for task in self.tidy_tasks(state)],
                         [("third", "accepted", ["tools/probe.py"])])
        self.assertEqual((self.shared("drafts/outline.md"), self.shared("drafts/todo.txt")), ([], []))
        self.assertEqual(self.scheduled(state), [("third", ["drafts/outline.md", "drafts/todo.txt", "tools/probe.py"])])

    async def test_a_partner_back_from_quota_has_what_was_taken_out_of_its_copy_put_back(self):
        # Codex's quota comes back while third sorts out what codex left, and codex is called for T3. Catches
        # its copy still holding those files when its call starts: the drafts third removed would be codex's
        # own again, handed to codex in a second tidy task or published with its next result.
        self.plan = [plan("T1"), plan("T2"), plan("T3", dependencies=("T1",))]
        self.leave_in_plan("codex", self.LEFT)
        decided = []

        def keep_the_script(cwd, context):
            decided.append(True)
            for path in ("drafts/outline.md", "drafts/todo.txt"):
                (cwd / path).unlink()
        self.tidy_by(keep_the_script)
        out = self.retire_at_work("codex")

        async def codex_back_once_third_decided():
            if not decided:
                return False
            if out:
                out.clear()
                # The others are down to their reserve, so the next ready task goes to codex.
                self.profiles.update(claude=("claude", "normal", True), third=("third", "normal", True))
                self.service.store.restore_active_quota_members(self.room_id, ["codex"])
                self.service.store.reconcile_team(self.room_id)
                self.service._wake(self.room_id)
            return True
        self.holds["T1"] = codex_back_once_third_decided
        await self.create(["claude", "codex", "third"])
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assertEqual(self.workers()["T3"], "codex")
        self.assertEqual([(event["provider"], event["source"]) for event in kinds(state, "private_tidy_scheduled")],
                         [("third", "codex")])
        self.assertEqual([(event["provider"], event["paths"]) for event in kinds(state, "private_tidy_released")],
                         [("codex", ["drafts/outline.md", "drafts/todo.txt", "tools/probe.py"])])
        self.assertEqual((self.private(self.room_id, "codex", "drafts/outline.md"),
                          self.private(self.room_id, "codex", "drafts/todo.txt")), (None, None))
        self.assertEqual((self.shared("drafts/outline.md"), self.shared("drafts/todo.txt")), ([], []))
        self.assertEqual(self.shared_text("tools/probe.py"), "print('probe')\n")
        self.assertEqual([(task["owner"], task["status"], task["write_paths"]) for task in self.tidy_tasks(state)],
                         [("third", "accepted", ["tools/probe.py"])])
        self.assertEqual(self.service._stranded_private_changes(self.room_id, "codex"), [])

    async def test_a_partner_held_back_but_still_callable_keeps_its_files_to_itself(self):
        # Codex is down to its account's reserve: it takes no pool work while claude can, but it is still
        # called to review, and its review calls leave files. Catches claude, free at every turn, being handed
        # codex's files: a partner that may be called keeps today's rule, its files wait for its own tidy task.
        self.profiles = {"codex": ("codex", "normal", True)}
        self.plan = [plan("T1"), plan("T2")]
        base = self.fake.handler

        async def handler(agent, context, cwd):
            if context["job"]["job_phase"] == "review" and context["self"] == "codex":
                for path, text in self.LEFT.items():
                    (cwd / path).parent.mkdir(parents=True, exist_ok=True)
                    (cwd / path).write_text(text)
            return await base(agent, context, cwd)
        self.fake.handler = handler
        self.tidy_by()
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual(self.workers(), {"T1": "claude", "T2": "claude"})
        self.assertEqual(self.scheduled(state), [])
        self.assertEqual(self.tidy_calls, [])
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assertEqual(self.service._stranded_private_changes(self.room_id, "codex"),
                         ["drafts/outline.md", "drafts/todo.txt", "tools/probe.py"])

    async def test_with_nobody_free_to_take_them_the_files_wait_and_the_room_carries_on(self):
        # Codex runs out of quota, and claude and third are both down to their account's reserve: the rule
        # that keeps a partner on its reserve from a tidy task of its own keeps it from codex's files too.
        # Catches the files being handed to one of them anyway, and the room stopping or waiting for the
        # user over them: the two finish the goal, and the files stay in codex's copy for a later look.
        self.profiles = {"claude": ("claude", "normal", True), "third": ("third", "normal", True)}
        self.plan = [plan("T1"), plan("T2")]
        self.leave_in_plan("codex", self.LEFT)
        self.tidy_by()
        self.retire_at_work("codex")
        await self.create(["claude", "codex", "third"])
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["retired_partners"]["codex"]["reason"], "agent_quota_exhausted")
        self.assertEqual(sorted(self.workers()), ["T1", "T2"])
        self.assertNotIn("codex", self.workers().values())
        self.assertEqual(self.scheduled(state), [])
        self.assertEqual(self.tidy_calls, [])
        self.assertEqual(self.kinds(state, "objective_stopped"), [])
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        for path, text in self.LEFT.items():
            self.assertEqual((self.shared(path), self.private(self.room_id, "codex", path)), ([], text.encode()), path)
        self.assertEqual(self.service._stranded_private_changes(self.room_id, "codex"),
                         ["drafts/outline.md", "drafts/todo.txt", "tools/probe.py"])


class RefusedAccountLeftovers(Tidying, refusal.AccountRefusal):
    locals().update({name: None for name in dir(refusal.AccountRefusal) if name.startswith("test_")})

    async def test_a_partner_whose_account_refused_it_is_not_handed_its_files(self):
        # Ember's planning call leaves files, then its account turns its work call away (403). Catches a
        # tidy task handed to ember anyway, which nobody may call until the user acts, and the draft
        # staying in ember's copy for good: one of the partners still working sorts it out.
        self.plan = [plan("T1"), plan("T2"), plan("T3")]
        self.refused = {"ember"}
        self.leave_in_plan("ember", {"drafts/ember.md": "Ember's draft.\n"})
        self.tidy_by()
        await self.create(["claude", "codex", "ember"])
        await self.settle()
        state = await self.state()
        self.assertEqual(self.retired(state), [("ember", "partner_account_refused")])
        self.assertEqual(len(self.scheduled(state)), 1)
        receiver = self.scheduled(state)[0][0]
        self.assertIn(receiver, {"claude", "codex"})
        self.assertEqual([(event["source"], event["paths"]) for event in kinds(state, "private_tidy_scheduled")],
                         [("ember", ["drafts/ember.md"])])
        self.assertEqual([call["member"] for call in self.tidy_calls], [receiver])
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assertEqual([(file["content"], file["owner"]) for file in self.service._project(self.room_id).files_for_paths(["drafts/ember.md"])],
                         [("Ember's draft.\n", receiver)])


    async def test_a_half_done_edit_to_a_task_taken_from_a_refused_partner_stays_put_and_only_its_stray_is_handed_over(self):
        # Ember's planning call leaves a draft outside every task; its work call on its folder task starts a
        # file in that folder, then its account turns the call away (403) and the task goes to another partner,
        # who redoes it from the shared copy. Catches the half-done file being carried to a partner still
        # working as if it were a stray, where it could be kept and published over the redone work; only the
        # draft is handed over.
        self.plan = [plan("T1", paths=["pkg1"]), plan("T2", paths=["pkg2"]), plan("T3", paths=["pkg3"])]
        self.refused = {"ember"}
        self.leave_in_plan("ember", {"drafts/ember.md": "Ember's draft.\n"})
        base = self.fake.handler

        async def handler(agent, context, cwd):
            # A folder task: the work goes into a file of that folder.
            if context["job"]["job_phase"] == "work" and context["task"]["title"] != PRIVATE_TIDY_TITLE:
                for folder in context["task"]["write_paths"]:
                    (cwd / folder).mkdir(parents=True, exist_ok=True)
                    (cwd / folder / "main.py").write_text(f"# {context['task']['id']} by {context['self']}\n")
                return native_reply(context, [{"type": "complete", "task_id": context["task"]["id"], "result": "Written."}])
            result = base(agent, context, cwd)
            return await result if inspect.isawaitable(result) else result
        self.fake.handler = handler
        self.tidy_by()
        refuse = self.service.native_invoke

        async def transport(agent, prompt, cwd, session_id=None, timeout=None, **options):
            context = json.loads(prompt.split("CONTEXT DATA:\n", 1)[1])
            if context["self"] == "ember" and context["job"]["job_phase"] == "work":
                folder = context["task"]["write_paths"][0]
                (cwd / folder).mkdir(parents=True, exist_ok=True)
                (cwd / folder / "half.py").write_text("def half_done(:\n")
            return await refuse(agent, prompt, cwd, session_id=session_id, timeout=timeout, **options)
        self.service.native_invoke = transport
        await self.create(["claude", "codex", "ember"])
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assertEqual(self.refusals, [("ember", "work", "T3")])
        self.assertEqual([(event["task_id"], event["previous_owner"], event["owner"]) for event in kinds(state, "task_taken_over")],
                         [("T3", "ember", "claude")])
        # Whichever of the two is free first gets the draft, and only the draft.
        self.assertEqual([(event["source"], event["paths"]) for event in kinds(state, "private_tidy_scheduled")],
                         [("ember", ["drafts/ember.md"])])
        receiver = self.scheduled(state)[0][0]
        self.assertIn(receiver, {"claude", "codex"})
        self.assertEqual([call["member"] for call in self.tidy_calls], [receiver])
        self.assertEqual([(task["owner"], task["status"], task["write_paths"]) for task in self.tidy_tasks(state)],
                         [(receiver, "accepted", ["drafts/ember.md"])])
        project = self.service._project(self.room_id)
        self.assertEqual([(file["path"], file["content"], file["owner"]) for file in project.files_for_paths(["drafts/ember.md", "pkg3/main.py"])],
                         [("drafts/ember.md", "Ember's draft.\n", receiver), ("pkg3/main.py", "# T3 by claude\n", "claude")])
        self.assertEqual(project.metadata_for_paths(["pkg3/half.py"]), [])
        self.assertEqual((self.private(self.room_id, "codex", "pkg3/half.py"), self.private(self.room_id, "claude", "pkg3/half.py"),
                          self.private(self.room_id, "ember", "pkg3/half.py")), (None, None, b"def half_done(:\n"))
        # Still in ember's copy, outside every task of its own, and handed to nobody.
        self.assertEqual(self.service._stranded_private_changes(self.room_id, "ember"), ["pkg3/half.py"])


class ParallelSessionLeftovers(Tidying, parallel.ParallelSessions):
    locals().update({name: None for name in dir(parallel.ParallelSessions) if name.startswith("test_")})

    async def test_a_parallel_sessions_copy_is_sorted_out_by_that_session(self):
        # Codex's second session reviews T1 while codex works on T2, and its review call leaves a note in
        # that session's own private copy. Catches the note going to codex's first session, whose copy does
        # not hold it and whose calls cannot publish it, or to nobody.
        self.limits = {"claude": 1, "codex": 2}
        self.plan = [plan("T1"), plan("T2")]
        base = self.fake.handler

        async def handler(agent, context, cwd):
            if context["job"]["job_phase"] == "review" and self.caller(context) == "codex~x2":
                (cwd / "review-notes.txt").write_text("What the review checked.\n")
            return await base(agent, context, cwd)
        self.fake.handler = handler
        self.tidy_by()

        async def until_handed_over():
            return bool(self.scheduled(await self.state()))
        self.holds["T2"] = until_handed_over
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual([job["provider"] for job in state["jobs"] if job["kind"] == "team_review"][:1], ["codex~x2"])
        self.assertEqual(self.scheduled(state), [("codex~x2", ["review-notes.txt"])])
        self.assertEqual([(task["owner"], task["status"]) for task in self.tidy_tasks(state)], [("codex~x2", "accepted")])
        self.assertEqual([call["member"] for call in self.tidy_calls], ["codex~x2"])
        self.assertEqual(self.service._project(self.room_id).files_for_paths(["review-notes.txt"])[0]["content"],
                         "What the review checked.\n")
        self.assertEqual(state["objective"]["status"], "complete", state["team"])

    async def test_with_one_partner_left_its_other_session_reviews_what_one_session_keeps_of_the_departed_files(self):
        # The room this was reported from: codex runs out of quota, and claude, the one partner left, runs two
        # sessions, so every result there is reviewed by claude's other session. Catches codex's files waiting
        # for good because no other partner is here to review, and the session that takes them reviewing its
        # own result: the other session reviews it, what it keeps is published, what it removes is not.
        self.limits = {"claude": 2, "codex": 2}
        self.plan = [plan("T1"), plan("T2")]
        self.leave_in_plan("codex", {"drafts/outline.md": "An outline an earlier call wrote.\n",
                                     "tools/probe.py": "print('probe')\n"})
        self.tidy_by(lambda cwd, context: (cwd / "drafts/outline.md").unlink())
        self.retire_at_work("codex")
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assertEqual(state["objective"]["retired_partners"]["codex"]["reason"], "agent_quota_exhausted")
        scheduled = [(event["provider"], event["source"], event["paths"]) for event in kinds(state, "private_tidy_scheduled")]
        self.assertEqual(len(scheduled), 1)
        receiver, source, paths = scheduled[0]
        self.assertEqual((receiver.split("~x")[0], source, paths),
                         ("claude", "codex", ["drafts/outline.md", "tools/probe.py"]))
        tidy, = self.tidy_tasks(state)
        self.assertEqual((tidy["owner"], tidy["review_kind"], tidy["status"], tidy["write_paths"]),
                         (receiver, "clone_review", "accepted", ["tools/probe.py"]))
        self.assertNotEqual(tidy["reviewer"], tidy["owner"])
        self.assertEqual(tidy["reviewer"].split("~x")[0], "claude")
        self.assertEqual([call["member"] for call in self.tidy_calls], [receiver])
        project = self.service._project(self.room_id)
        self.assertEqual(project.metadata_for_paths(["drafts/outline.md"]), [])
        self.assertEqual([(file["path"], file["content"], file["owner"]) for file in project.files_for_paths(["tools/probe.py"])],
                         [("tools/probe.py", "print('probe')\n", receiver)])
        self.assertEqual(self.service._stranded_private_changes(self.room_id, "codex"), [])

    async def test_a_session_its_partner_may_no_longer_run_has_its_note_sorted_out_by_that_partner_once(self):
        # Codex's second session reviews T1 and leaves a note in its own copy; codex may then run one session
        # only, so the second is no longer in the round. Catches the note going to claude while codex itself
        # may still be called (a session of the same partner takes it first), and, when codex may run two
        # sessions again before its task for the note is done, the second session being handed the same note.
        self.limits = {"claude": 1, "codex": 2}
        self.plan = [plan("T1"), plan("T2")]
        base = self.fake.handler

        async def handler(agent, context, cwd):
            if context["job"]["job_phase"] == "review" and self.caller(context) == "codex~x2":
                (cwd / "review-notes.txt").write_text("What the review checked.\n")
                self.limits["codex"] = 1
            return await base(agent, context, cwd)
        self.fake.handler = handler
        looked, seen = {}, {}

        async def claude_looks_once_t1_is_accepted():
            if (await self.statuses()).get("T1") != "accepted":
                return False
            if "claude" not in looked:
                looked["claude"] = await self.service._tidy_private_changes(self.room_id, "claude")
            return True
        self.holds["T2"] = claude_looks_once_t1_is_accepted

        async def second_session_back():
            if "codex~x2" not in looked:
                self.limits["codex"] = 2
                looked["codex~x2"] = await self.service._tidy_private_changes(self.room_id, "codex~x2")
                looked["scheduled"] = self.scheduled(await self.state())
            return True
        self.tidy_by(lambda cwd, context: seen.update(note=(cwd / "review-notes.txt").read_text()), before=second_session_back)
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual([job["provider"] for job in state["jobs"] if job["kind"] == "team_review"][:1], ["codex~x2"])
        self.assertEqual(looked, {"claude": False, "codex~x2": False, "scheduled": [("codex", ["review-notes.txt"])]})
        self.assertEqual([(event["provider"], event["source"]) for event in kinds(state, "private_tidy_scheduled")],
                         [("codex", "codex~x2")])
        self.assertEqual([(task["owner"], task["status"]) for task in self.tidy_tasks(state)], [("codex", "accepted")])
        self.assertEqual([call["member"] for call in self.tidy_calls], ["codex"])
        self.assertEqual(seen, {"note": "What the review checked.\n"})
        self.assertEqual([(file["content"], file["owner"]) for file in self.service._project(self.room_id).files_for_paths(["review-notes.txt"])],
                         [("What the review checked.\n", "codex")])
        self.assertEqual(self.service._stranded_private_changes(self.room_id, "codex~x2"), [])
        self.assertEqual(state["objective"]["status"], "complete", state["team"])


if __name__ == "__main__":
    import unittest
    unittest.main()
