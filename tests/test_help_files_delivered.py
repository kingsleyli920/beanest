"""A partner that answers a help request by changing files delivers them; the room goes on.

The real case: one partner asked another to record the clips its task was
missing. The helper recorded them into that task's own folder, 208 files, and
its answer failed (native_changes_not_imported): the whole room stopped and two
other calls were cut off mid-recording. Now the helper gets a task of its own
to publish them, and the task that asked waits for it.

Fictional project and partners on real SQLite, real private trees and the real
job loop; only the native transport is synthetic (see test_task_pool).
"""
import inspect

from test_native_room_service import native_reply
import test_publish_conflict_holds_task as conflicts
import test_stranded_private_files as stranded

plan = conflicts.plan


class HelpFilesDelivered(stranded.Tidying, conflicts.PublishConflictHoldsTask):
    # Only the cases below; the other cases run in their own modules.
    locals().update({name: None for name in dir(conflicts.PublishConflictHoldsTask) if name.startswith("test_")})

    WROTE = {"clips/one.txt": "first clip\n", "clips/two.txt": "second clip\n", "notes.md": "Notes with the clips listed.\n"}

    def helped(self, answer=native_reply, *, writes=WROTE):
        """claude's T1 asks third for the clips while codex is busy with T2 until T1 is accepted.

        third writes `writes` in its first help call and replies answer(context). self.resumed
        collects what claude's private copy held, and what it was told, when T1 went on."""
        self.plan = [plan("T1"), plan("T2")]
        base, asked, self.help_calls, self.resumed = self.fake.handler, [], [], []

        async def until_t1_accepted():
            return (await self.statuses()).get("T1") == "accepted"
        self.holds["T2"] = until_t1_accepted

        async def handler(agent, context, cwd):
            phase, task = context["job"]["job_phase"], context["task"]
            if phase == "work" and task["id"] == "T1":
                if not asked:
                    asked.append(True)
                    await self.until(lambda: ("codex", "T2") in self.works, "T2 never started")
                    return native_reply(context, [{"type": "request_help", "task_id": "T1", "to": "third",
                                                   "capability": "text", "text": "Record the two missing clips."}])
                self.resumed.append(({path: (cwd / path).read_text() if (cwd / path).exists() else None for path in self.WROTE},
                                     task["help_result"]))
            if phase == "help":
                self.help_calls.append(context["self"])
                if len(self.help_calls) == 1:
                    for path, text in writes.items():
                        (cwd / path).parent.mkdir(parents=True, exist_ok=True)
                        (cwd / path).write_text(text)
                    return answer(context)
                return native_reply(context)
            result = base(agent, context, cwd)
            return await result if inspect.isawaitable(result) else result
        self.fake.handler = handler
        self.tidy_by()

    async def finished(self):
        await self.create(["claude", "codex", "third"])
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assert_nobody_cut_off(state)
        self.assertEqual(self.work_jobs(state, "T2"), [("completed", None)], "the call running beside it finished")
        return state

    def assert_delivered(self, state):
        """third published its files, someone else reviewed them, and nothing is left in its copy."""
        self.assertEqual(self.scheduled(state), [("third", ["clips/one.txt", "clips/two.txt", "notes.md"])])
        tidy, = self.tidy_tasks(state)
        self.assertEqual((tidy["owner"], tidy["status"], sorted(tidy["write_paths"])),
                         ("third", "accepted", ["clips/one.txt", "clips/two.txt", "notes.md"]))
        self.assertNotEqual(tidy["reviewer"], "third")
        self.assertEqual({path: self.shared_text(path) for path in self.WROTE}, self.WROTE)
        self.assertEqual(self.service.store.native_workspace(self.room_id, "third")["blocked"], [])
        return tidy

    async def test_what_a_helper_changed_is_published_before_the_task_that_asked_goes_on(self):
        # Catches the reported stop; the files staying in the helper's copy; and the asking task going
        # on without them, or without being told where they came from.
        self.helped()
        state = await self.finished()
        self.assertEqual([job["error"] for job in state["jobs"] if job["error"]], [])
        self.assertEqual(self.help_calls, ["third"])
        tidy = self.assert_delivered(state)
        self.assertIn("while helping with task T1", tidy["description"])
        parent = next(task for task in state["team"]["tasks"] if task["id"] == "T1")
        self.assertEqual(parent["dependencies"], [tidy["id"]])
        (seen, told), = self.resumed
        self.assertEqual(seen, self.WROTE)
        self.assertIn("The helper changed 3 file(s) for this. They were delivered and reviewed in task " + tidy["id"], told)

    async def test_an_answer_without_changes_adds_no_task(self):
        # Catches every ordinary answer costing a task and a review.
        self.helped(writes={})
        state = await self.finished()
        self.assertEqual((self.scheduled(state), self.tidy_tasks(state)), ([], []))
        self.assertEqual(next(task for task in state["team"]["tasks"] if task["id"] == "T1")["dependencies"], [])
        self.assertEqual(len(self.resumed), 1)

    async def test_a_malformed_answer_is_corrected_and_its_files_are_delivered(self):
        # Catches a helper that wrote files and then formed its reply wrongly stopping the room
        # (native_side_effects_unconfirmed), and the corrected reply forgetting the first one's files.
        self.helped(lambda context: native_reply(context, [{"type": "complete"}]))
        state = await self.finished()
        self.assertEqual([job["error"] for job in state["jobs"] if job["error"]], ["invalid_team_commands"])
        self.assertEqual(self.help_calls, ["third", "third"])
        tidy = self.assert_delivered(state)
        self.assertEqual(self.resumed[0][0], self.WROTE)
        self.assertIn(tidy["id"], self.resumed[0][1])

    async def test_a_helper_that_dies_after_writing_is_asked_again_and_the_others_go_on(self):
        # Catches a helper's crash stopping every call because it had written something, and what it
        # wrote staying in its private copy for good.
        self.helped()
        self.fail_calls("help", "T1")
        state = await self.finished()
        self.assertEqual([job["error"] for job in state["jobs"] if job["error"]], ["cli_nonzero_exit"])
        self.assertEqual(self.help_calls, ["third", "third"])
        self.assert_delivered(state)

    async def test_a_file_of_the_helpers_own_task_is_published_with_that_task(self):
        # Catches a tidy task being made for a file one of the helper's own unfinished tasks lists: it
        # would have nothing to publish, and the task that asked would wait for it all the same.
        self.helped(writes={"T3.py": "# started while helping\n"})
        self.plan.append(plan("T3", dependencies=["T1"]))
        inner = self.fake.handler

        async def handler(agent, context, cwd):
            if context["job"]["job_phase"] == "help":
                # T3, which waits for T1, is already the helper's.
                with self.service.store._connection(write=True) as db:
                    db.execute("UPDATE shared_tasks SET owner='third',status='assigned' WHERE room_id=? AND id='T3'", (self.room_id,))
            return await inner(agent, context, cwd)
        self.fake.handler = handler
        state = await self.finished()
        self.assertEqual(self.help_calls, ["third"])
        self.assertEqual((self.scheduled(state), self.tidy_tasks(state)), ([], []))
        tasks = {task["id"]: task for task in state["team"]["tasks"]}
        self.assertEqual(tasks["T1"]["dependencies"], [])
        self.assertEqual((tasks["T3"]["owner"], tasks["T3"]["status"]), ("third", "accepted"))
        self.assertEqual(self.shared_text("T3.py"), "# T3 by third\n")
