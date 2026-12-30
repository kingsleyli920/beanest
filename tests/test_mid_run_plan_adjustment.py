"""A partner answering the user changes unstarted work mid-run without stopping work in progress.

Fictional projects and partner mixes; the store tests use real SQLite and the
service test drives the real job loop with only the native transport synthetic.
"""
import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from local_agent_coordinator.native_outcome import REPLY_MISTAKES
from local_agent_coordinator.room_store import RoomError, RoomStore
from tests import test_native_room_service as native
from tests import test_task_pool as pool
from test_team_store import proposal
from wait_support import poll_async

native_reply = native.native_reply


def adjust(task_id, dependencies, paths):
    return {"type": "adjust", "task_id": task_id, "dependencies": list(dependencies), "write_paths": list(paths)}


class MidRunStore(unittest.TestCase):
    """A three-partner board: L1 running, L2 waits on L1, D1 waits on L1 without needing it, I1 waits on L2."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = RoomStore(Path(self.directory.name) / "rooms.sqlite3", clock=lambda: 1000.0,
                               agents={"claude": "Claude", "codex": "Codex", "kimi": "Kimi"})
        # Planned owners stay put, so each case knows who holds what.
        native.planned_owners(self.store)
        self.room_id = self.store.create_room("Ship the report tool", "claude", str(uuid4()), collaboration=True,
                                              **getattr(self, "room_options", {}))[0]
        plans = {provider: self.store.claim(self.room_id, provider) for provider in ("claude", "codex", "kimi")}
        self.finish(plans["claude"], [proposal("L1", paths=["load.py"]),
                                      proposal("L2", dependencies=["L1"], paths=["core.py", "side.py"]),
                                      proposal("D1", dependencies=["L1"], paths=["docs.md"]),
                                      proposal("I1", dependencies=["L2"], paths=["main.py"]),
                                      {"type": "claim", "task_id": "D1"}, {"type": "claim", "task_id": "I1"}, {"type": "plan_ready"}])
        self.finish(plans["codex"], [{"type": "claim", "task_id": "L2"}, {"type": "plan_ready"}])
        self.finish(plans["kimi"], [{"type": "claim", "task_id": "L1"}, {"type": "plan_ready"}])
        for _ in range(6):
            if self.snapshot()["team"]["phase"] == "working":
                break
            for provider in ("claude", "codex", "kimi"):
                job = self.store.claim(self.room_id, provider)
                if job and job["kind"] in {"team_coordinate", "team_plan"}:
                    self.finish(job, [{"type": "plan_ready"}])
        self.assertEqual(self.snapshot()["team"]["phase"], "working")
        self.l1_work = self.store.claim(self.room_id, "kimi")
        self.assertEqual((self.l1_work["kind"], self.l1_work["team"]["task_id"]), ("team_work", "L1"))
        self.revision = self.snapshot()["team"]["revision"]

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def snapshot(self):
        return self.store.snapshot(self.room_id)

    def tasks(self):
        return {task["id"]: task for task in self.snapshot()["team"]["tasks"]}

    def finish(self, job, commands):
        self.assertTrue(self.store.prevalidate_team_result(job["id"], commands))
        self.store.finish_job(job["id"], message="Concrete response", team_commands=commands)

    def user_reply_job(self, provider):
        self.assertTrue(self.store.send_message(self.room_id, "Split off the part that does not need L1.", provider, str(uuid4())))
        job = self.store.claim(self.room_id, provider)
        self.assertEqual(job["kind"], "team_user")
        return job

    def refused(self, job, commands, code):
        before = self.tasks()
        with self.assertRaises(RoomError) as error:
            self.store.prevalidate_team_result(job["id"], commands)
        self.assertEqual(error.exception.code, code)
        self.assertEqual(self.tasks(), before, "a refused reply changes nothing")

    def split(self):
        return [proposal("L2a", paths=["side.py"]), adjust("L2", ["L1"], ["core.py"]), adjust("D1", [], ["docs.md"]),
                adjust("I1", ["L2", "L2a"], ["main.py"])]

    def test_the_author_splits_and_drops_a_dependency_while_l1_keeps_running(self):
        # Catches a mid-run reply being locked out, the revision bump forcing re-confirmation, or the split part never offered.
        job = self.user_reply_job("claude")
        self.finish(job, self.split())
        tasks = self.tasks()
        self.assertEqual((tasks["L2a"]["status"], tasks["L2a"]["owner"], tasks["L2a"]["write_paths"]), ("assigned", "codex", ["side.py"]))
        self.assertEqual((tasks["L2"]["dependencies"], tasks["L2"]["write_paths"]), (["L1"], ["core.py"]))
        self.assertEqual(tasks["D1"]["dependencies"], [])
        self.assertEqual(tasks["I1"]["dependencies"], ["L2", "L2a"])
        self.assertEqual(tasks["L1"]["status"], "working", "the running task is untouched")
        snapshot = self.snapshot()
        self.assertEqual(snapshot["team"]["revision"], self.revision)
        self.assertTrue(all(member["plan_ready"] for member in snapshot["team"]["members"]))
        self.assertEqual(next(job for job in snapshot["jobs"] if job["id"] == self.l1_work["id"])["status"], "working")
        event = next(event for event in snapshot["events"] if event["kind"] == "plan_adjusted")
        self.assertEqual((event["sender"], [item["task_id"] for item in event["added"]]), ("claude", ["L2a"]))
        self.assertEqual({item["task_id"]: (item["previous_dependencies"], item["dependencies"]) for item in event["adjusted"]},
                         {"L2": (["L1"], ["L1"]), "D1": (["L1"], []), "I1": (["L2"], ["L2", "L2a"])})
        self.assertEqual(next(item for item in event["adjusted"] if item["task_id"] == "L2")["previous_write_paths"], ["core.py", "side.py"])
        # The author now has D1 to do; codex only waits on L1, so the free codex took L2a from the pool at once.
        self.assertEqual(self.store.claim(self.room_id, "claude")["team"]["task_id"], "D1")
        work = self.store.claim(self.room_id, "codex")
        self.assertEqual((work["kind"], work["team"]["task_id"]), ("team_work", "L2a"))
        self.assertEqual(self.tasks()["L1"]["status"], "working")

    def test_a_partner_working_a_task_fixes_the_plan_next_to_its_own_result(self):
        # Catches a partner that sees the plan slowing the round having to stop its own task and wait for a
        # replan, or for the user to say something, before the unstarted part of the board can change
        # (2026-12-07: six independent batches stayed one chain while the partner working them saw it).
        self.finish(self.l1_work, self.split() + [{"type": "complete", "task_id": "L1", "result": "Loader done."}])
        tasks = self.tasks()
        self.assertEqual((tasks["L2a"]["status"], tasks["L2"]["write_paths"], tasks["D1"]["dependencies"]),
                         ("assigned", ["core.py"], []))
        self.assertEqual(tasks["L1"]["status"], "review")
        snapshot = self.snapshot()
        self.assertEqual(snapshot["team"]["revision"], self.revision, "nobody re-confirms the plan")
        self.assertTrue(all(member["plan_ready"] for member in snapshot["team"]["members"]))
        event = next(event for event in snapshot["events"] if event["kind"] == "plan_adjusted")
        self.assertEqual((event["sender"], [item["task_id"] for item in event["added"]]), ("kimi", ["L2a"]))

    def test_a_work_call_cannot_change_its_own_task(self):
        # Catches a work call rewriting the task it is running.
        self.refused(self.l1_work, [adjust("L1", [], ["load.py"]), {"type": "complete", "task_id": "L1", "result": "Done."}],
                     "team_plan_locked")
        # A new task listing a file L2 lists is no mistake any more (it was refused as
        # team_write_path_conflict, which is all this second check used to catch).
        self.assertTrue(self.store.prevalidate_team_result(self.l1_work["id"], [proposal("L2a", paths=["side.py"])]))

    def test_a_task_id_another_partner_took_meanwhile_sends_the_reply_back_instead_of_stopping(self):
        # Catches the real room where two partners answered one message, both named their first new
        # task the same, and the second reply stopped the whole goal and cut off four running calls.
        first, second = self.user_reply_job("claude"), self.user_reply_job("codex")
        self.finish(first, self.split())
        self.refused(second, [proposal("L2a", paths=["extra.py"])], "team_plan_adjusted_meanwhile")
        # Without another partner's change in between, a taken id is still a slip in the reply to correct.
        self.finish(second, [])
        work = self.store.claim(self.room_id, "codex")  # free again, codex takes the split part first
        self.finish(work, [{"type": "complete", "task_id": "L2a", "result": "Side part done."}])
        fresh = self.user_reply_job("codex")
        self.refused(fresh, [proposal("L2a", paths=["extra.py"])], "team_task_conflict")
        self.refused(fresh, [proposal("X1", paths=["x.py"]), proposal("X1", paths=["y.py"])], "team_task_conflict")
        self.assertIn("team_task_conflict", REPLY_MISTAKES, "a taken id would stop the goal instead of being corrected")
        self.assertEqual(self.snapshot()["team"]["phase"], "working")

    def test_any_partner_answering_the_user_may_split(self):
        # Catches the change being locked to the plan author: the author is often busy with the longest task,
        # so the user's request would wait for it while idle partners sit.
        job = self.user_reply_job("codex")
        self.finish(job, self.split())
        tasks = self.tasks()
        # codex is free once it has answered, so it takes the part it split off.
        self.assertEqual((tasks["L2a"]["owner"], tasks["L2a"]["status"], tasks["D1"]["dependencies"]), ("codex", "assigned", []))
        event = next(event for event in self.snapshot()["events"] if event["kind"] == "plan_adjusted")
        self.assertEqual(event["sender"], "codex")
        self.assertEqual(self.snapshot()["team"]["revision"], self.revision)

    def test_a_change_made_from_a_board_another_partner_already_adjusted_is_sent_back(self):
        # Catches two partners answering one user message both splitting the same task from the same old board.
        first, second = self.user_reply_job("claude"), self.user_reply_job("codex")
        self.finish(first, self.split())
        self.refused(second, [proposal("L2b", paths=["extra.py"])], "team_plan_adjusted_meanwhile")
        # Plain replies and a call that began after the change still go through.
        self.assertTrue(self.store.prevalidate_team_result(second["id"], []))
        self.finish(second, [])
        # Free again, codex takes the split part straight from the pool.
        work = self.store.claim(self.room_id, "codex")
        self.assertEqual((work["kind"], work["team"]["task_id"]), ("team_work", "L2a"))
        self.finish(work, [{"type": "complete", "task_id": "L2a", "result": "Side part done."}])
        fresh = self.user_reply_job("codex")
        self.finish(fresh, [proposal("L2b", paths=["extra.py"])])
        self.assertIn("L2b", self.tasks())

    def test_freed_work_goes_to_idle_partners_at_once(self):
        # Catches the real run where the user freed T3 but it stayed queued behind Codex's long T1 while Claude sat idle:
        # tasks freed by a mid-run change must go straight to whoever is free.
        room = self.store.create_room("Fictional ledger, slug and clamp", "codex", str(uuid4()), collaboration=True)[0]
        plans = {provider: self.store.claim(room, provider) for provider in ("claude", "codex", "kimi")}
        self.finish(plans["codex"], [proposal("T1", paths=["ledger.py"]), proposal("T2", dependencies=["T1"], paths=["slug.py"]),
                                     proposal("T3", dependencies=["T2"], paths=["clamp.py"]), {"type": "plan_ready"}])
        self.finish(plans["kimi"], [{"type": "plan_ready"}])
        self.finish(plans["claude"], [{"type": "plan_ready"}])
        for _ in range(6):
            if self.store.snapshot(room)["team"]["phase"] == "working":
                break
            for provider in ("claude", "codex", "kimi"):
                job = self.store.claim(room, provider)
                if job and job["kind"] in {"team_coordinate", "team_plan"}:
                    self.finish(job, [{"type": "plan_ready"}])
        owners = lambda: {task["id"]: task["owner"] for task in self.store.snapshot(room)["team"]["tasks"]}
        self.assertEqual(owners(), {"T1": "claude", "T2": None, "T3": None})
        self.assertEqual(self.store.claim(room, "claude")["team"]["task_id"], "T1")
        self.assertTrue(self.store.send_message(room, "Slug and clamp do not need the ledger; run them now.", "codex", str(uuid4())))
        reply = self.store.claim(room, "codex")
        self.assertEqual(reply["kind"], "team_user")
        self.finish(reply, [adjust("T2", [], ["slug.py"]), adjust("T3", [], ["clamp.py"])])
        self.assertEqual(owners(), {"T1": "claude", "T2": "codex", "T3": "kimi"})
        self.assertEqual(self.store.claim(room, "codex")["team"]["task_id"], "T2")
        self.assertEqual(self.store.claim(room, "kimi")["team"]["task_id"], "T3")

    def test_a_started_or_reviewed_task_cannot_be_adjusted(self):
        # Catches a dependency or path being changed under a running call or a delivered result.
        job = self.user_reply_job("claude")
        self.refused(job, [adjust("L1", [], ["load.py"])], "team_plan_locked")
        self.finish(self.l1_work, [{"type": "complete", "task_id": "L1", "result": "Loaded."}])
        self.assertEqual(self.tasks()["L1"]["status"], "review")
        self.refused(job, [adjust("L1", [], ["load.py"])], "team_plan_locked")

    def test_a_started_task_nobody_is_working_on_gives_files_away_and_nothing_else(self):
        # Catches files staying locked to a started task while its owner waits or works elsewhere, so
        # idle partners wait for one member; and catches such a task losing a dependency, gaining
        # nothing-released "adjustments", or the release going unreported to whoever takes the files.
        with self.store._connection(write=True) as db:  # Fixture: L1 holds two files.
            db.execute("UPDATE shared_tasks SET write_paths_json=? WHERE room_id=? AND id='L1'",
                       ('["load.py", "extra.py"]', self.room_id))
        job = self.user_reply_job("claude")
        self.refused(job, [proposal("X1", paths=["extra.py"]), adjust("L1", [], ["load.py"])], "team_plan_locked")
        self.finish(self.l1_work, [{"type": "request_help", "task_id": "L1", "to": "codex",
                                    "text": "Which loader format?", "capability": "text"}])
        self.assertEqual(self.tasks()["L1"]["status"], "waiting_peer")
        self.refused(job, [adjust("L1", [], ["load.py", "extra.py"])], "team_plan_locked")
        self.refused(job, [proposal("X1", paths=["extra.py"]), adjust("L1", ["X1"], ["load.py"])], "team_plan_locked")
        self.finish(job, [proposal("X1", paths=["extra.py"]), adjust("L1", [], ["load.py"])])
        tasks = self.tasks()
        self.assertEqual((tasks["L1"]["status"], tasks["L1"]["owner"], tasks["L1"]["write_paths"]),
                         ("waiting_peer", "kimi", ["load.py"]))
        self.assertEqual(tasks["X1"]["write_paths"], ["extra.py"])
        event = next(event for event in self.snapshot()["events"] if event["kind"] == "plan_adjusted")
        self.assertEqual([(item["task_id"], item.get("released_by_started_task"), item.get("previous_owner"),
                           item["previous_write_paths"], item["write_paths"]) for item in event["adjusted"]],
                         [("L1", True, "kimi", ["load.py", "extra.py"], ["load.py"])])

    def test_a_partner_with_nothing_to_do_is_told_what_waits_behind_busy_partners_once(self):
        # Catches the real room where one partner held three tasks, another two, and a third sat idle
        # for an hour: tasks belong to their owners, the pool was empty, and nothing told the idle one.
        # Also catches asking a partner that has work of its own, and asking twice about the same board.
        with self.store._connection(write=True) as db:  # Fixture: codex owns nothing; kimi has L2 after L1.
            db.execute("UPDATE shared_tasks SET owner='kimi' WHERE room_id=? AND id='L2'", (self.room_id,))
        self.finish(self.user_reply_job("claude"), [adjust("D1", [], ["docs.md"]), adjust("I1", [], ["main.py"])])
        d1 = self.store.claim(self.room_id, "claude")
        self.assertEqual((d1["kind"], d1["team"]["task_id"]), ("team_work", "D1"))
        self.store.reconcile_team(self.room_id)  # the next hand-out, now that the call is running
        self.assertEqual([event for event in self.snapshot()["events"] if event["kind"] == "queued_work_offered"], [],
                         "a call that has only just started is not worth a question")
        self.store.clock = lambda: 1000.0 + 300
        self.store.reconcile_team(self.room_id)
        offered = [event for event in self.snapshot()["events"] if event["kind"] == "queued_work_offered"]
        self.assertEqual([(event["provider"], event["tasks"]) for event in offered], [("codex", [["I1", "claude"]])])
        ask = self.store.claim(self.room_id, "codex")
        self.assertEqual(ask["kind"], "team_user")
        self.assertIn("You hold no unfinished task and the pool has nothing for you", ask["text"])
        self.assertIn("- I1 (owner claude, now working on D1): ", ask["text"])
        self.assertNotIn("L2", ask["text"], "a task still waiting for its prerequisite is not on offer")
        self.finish(ask, [])
        self.store.reconcile_team(self.room_id)
        self.assertEqual(len([event for event in self.snapshot()["events"] if event["kind"] == "queued_work_offered"]), 1)
        self.assertIsNone(self.store.claim(self.room_id, "codex"))
        self.assertEqual(self.tasks()["I1"]["owner"], "claude")

    def test_a_task_with_a_queued_work_call_cannot_be_adjusted(self):
        # Catches a queued call being treated as unstarted: it is the owner's next step on the old binding.
        job = self.user_reply_job("claude")
        self.finish(job, [adjust("D1", [], ["docs.md"])])
        self.assertEqual(self.tasks()["D1"]["status"], "assigned")
        queued = [item for item in self.snapshot()["jobs"] if item["kind"] == "team_work" and item["status"] == "queued"]
        self.assertEqual([item["provider"] for item in queued], ["claude"])
        # A second reply from the author while that call is still queued; the busy gate would normally hold it back.
        team = self.store._team
        with self.store._connection(write=True) as db, patch.object(team, "_busy", return_value=False):
            self.assertTrue(team._queue(db, self.room_id, "claude", "user", text="Another note."))
            second = db.execute("SELECT j.id FROM jobs j JOIN team_jobs t ON t.job_id=j.id WHERE t.phase='user' "
                                "AND j.provider='claude' AND j.status='queued'").fetchone()[0]
            db.execute("UPDATE jobs SET status='working' WHERE id=?", (second,))
        self.refused({"id": second}, [adjust("D1", ["L1"], ["docs.md"])], "team_plan_locked")

    def test_a_cycle_refuses_the_whole_reply(self):
        # Catches a valid proposal being kept while the adjustment that closes a loop is dropped.
        job = self.user_reply_job("claude")
        self.refused(job, [proposal("L2a", paths=["extra.py"]), adjust("L2", ["L1", "I1"], ["core.py", "side.py"])],
                     "invalid_team_dependencies")

    def test_a_split_that_leaves_the_path_behind_is_accepted_and_both_list_it(self):
        # Catches the old refusal (team_write_path_conflict) of two unrelated tasks listing one
        # file: write_paths are not a lock, and results changing one file are merged.
        job = self.user_reply_job("claude")
        before = self.tasks()["L2"]["write_paths"]
        self.assertIn("side.py", before)
        self.finish(job, [proposal("L2a", paths=["side.py"]), adjust("D1", [], ["docs.md"])])
        tasks = self.tasks()
        self.assertEqual((tasks["L2a"]["write_paths"], tasks["L2"]["write_paths"]), (["side.py"], before))
        self.assertEqual(tasks["L2a"]["dependencies"], [])

    def test_an_adjustment_cannot_add_a_path(self):
        # Catches adjust being used to grant an unstarted task files it never had.
        job = self.user_reply_job("claude")
        self.refused(job, [adjust("D1", [], ["docs.md", "core.py"])], "invalid_team_task")


class BlockedWhileOthersWork(MidRunStore):
    """The same board on an objective that keeps going by itself: a block for the team asks for a replan."""
    room_options = {"execution_policy": {"mode": "autonomous"}}

    def queued(self):
        return sorted((job["provider"], job["kind"]) for job in self.snapshot()["jobs"] if job["status"] in {"queued", "working"})

    def offers(self):
        return [(event["provider"], event["settled"]) for event in self.snapshot()["events"] if event["kind"] == "blocked_tasks_offered"]

    def test_a_free_partner_is_asked_at_once_and_its_new_task_becomes_the_prerequisite(self):
        # Catches the real room where two tasks stayed blocked for over an hour: the replan waits until no
        # call runs, a long work call was always running, and three free partners were never asked. Also
        # catches asking the partner that just reported the block, asking twice for the same board, and
        # the blocked task not waiting for what the asked partner added.
        self.finish(self.user_reply_job("claude"), [adjust("D1", [], ["docs.md"])])
        d1 = self.store.claim(self.room_id, "claude")
        self.assertEqual((d1["kind"], d1["team"]["task_id"]), ("team_work", "D1"))
        self.finish(self.l1_work, [{"type": "block", "task_id": "L1", "cause": "coordination_required",
                                    "reason": "Needs a loader format nobody owns."}])
        self.assertEqual(self.queued(), [("claude", "team_work"), ("codex", "team_user")])
        self.assertEqual(self.offers(), [("codex", 0)])
        offer = self.store.claim(self.room_id, "codex")
        self.assertIn("The host is asking, not the user.", offer["text"])
        self.assertIn("- L1 (owner kimi): Needs a loader format nobody owns.", offer["text"])
        self.finish(offer, [proposal("X1", paths=["x.py"])])
        self.store.reconcile_team(self.room_id)
        self.assertEqual(self.offers(), [("codex", 0)], "the same board is not asked about twice")
        self.assertEqual(self.snapshot()["team"]["phase"], "working")
        l1 = self.tasks()["L1"]
        self.assertEqual((l1["status"], l1["owner"], l1["dependencies"]), ("assigned", "kimi", ["X1"]))
        x1 = self.tasks()["X1"]
        self.assertEqual((x1["status"], x1["owner"]), ("assigned", "codex"))
        self.assertEqual(self.queued(), [("claude", "team_work"), ("codex", "team_work")])
        self.assertEqual([event for event in self.snapshot()["events"] if event["kind"] == "internal_replan_started"], [])

    def test_a_block_is_offered_at_once_even_while_a_review_runs(self):
        # Catches a free partner sitting idle next to a block because some other call is still running.
        self.finish(self.user_reply_job("claude"), [adjust("D1", [], ["docs.md"])])
        self.finish(self.store.claim(self.room_id, "claude"), [{"type": "complete", "task_id": "D1", "result": "Docs written."}])
        self.assertEqual(self.queued(), [("codex", "team_review"), ("kimi", "team_work")])
        self.finish(self.l1_work, [{"type": "block", "task_id": "L1", "cause": "coordination_required",
                                    "reason": "Needs a loader format nobody owns."}])
        self.assertEqual(self.queued(), [("claude", "team_user"), ("codex", "team_review")])
        self.assertEqual(self.offers(), [("claude", 0)])


class MidRunSchema(unittest.TestCase):
    def test_a_partner_that_did_not_write_the_plan_can_send_the_change_in_a_user_reply(self):
        # Catches per-phase schemas (Codex, Kimi) leaving propose/adjust out for anyone but the plan author,
        # so the partner the user asked could not express the split at all.
        from local_agent_coordinator.room_response_schema import command_shape
        kinds, _ = command_shape(team_phase="user", can_propose=False, native=True)
        self.assertEqual(sorted(kinds), ["adjust", "allocate", "claim", "propose"])
        kinds, _ = command_shape(team_phase="coordinate", can_propose=False, native=True)
        self.assertEqual(sorted(kinds), ["allocate", "claim", "plan_ready"])


class MidRunService(unittest.IsolatedAsyncioTestCase):
    """A fictional project with three partners on three tools, through real storage and the job loop."""
    settle = native.NativeRoomServiceTests.settle
    asyncTearDown = native.NativeRoomServiceTests.asyncTearDown
    asyncSetUp = pool.PoolService.asyncSetUp
    create = pool.PoolService.create
    state = pool.PoolService.state
    statuses = pool.PoolService.statuses
    workers = pool.PoolService.workers
    other_planners_done = pool.PoolService.other_planners_done

    async def handler(self, agent, context, cwd):
        if context["job"]["job_phase"] != "user":
            return await pool.PoolService.handler(self, agent, context, cwd)
        self.user_replies.append(context["self"])
        if getattr(self, "answers_only", False):
            self.answering[context["self"]] = context.get("answering_now")
            # Replies overlap as real ones do: a reply takes far longer than starting the next call.
            # Hold this one until everyone expected has started, instead of for a fixed moment a
            # slow machine can outlast.
            together = getattr(self, "answer_together", set())
            await poll_async(lambda: together <= set(self.answering), timeout=5,
                             describe=lambda _: f"answering so far: {self.answering}")
            return native_reply(context, [])
        self.plan.append(pool.plan("L2a", paths=["l2_side.py"]))
        return native_reply(context, [
            native.proposal("L2a", paths=["l2_side.py"], capability="python", dependencies=[]),
            adjust("L2", ["L1"], ["l2_core.py"]), adjust("D1", [], ["D1.py"]), adjust("I1", ["L2", "L2a"], ["I1.py"])])

    async def test_a_split_runs_while_the_long_task_keeps_working(self):
        # Catches a mid-run split waiting for in-flight work: the new task and the freed task must run while L1 is held,
        # and L1 must never be cancelled, replanned or restarted.
        self.plan = [pool.plan("L1"), pool.plan("L2", dependencies=["L1"], paths=["l2_core.py", "l2_side.py"]),
                     pool.plan("D1", dependencies=["L1"]), pool.plan("I1", dependencies=["L2"])]
        self.user_replies = []
        seen = {}

        async def until():
            status = await self.statuses()
            if status.get("L2a") == "accepted" and status.get("D1") == "accepted":
                seen["while_l1_working"] = status["L1"]
                return True
            return False
        self.holds["L1"] = until
        await self.create(["claude", "codex", "ember"])
        for _ in range(300):
            state = await self.state()
            if ("claude", "L1") in self.works and not any(
                    job["provider"] in {"codex", "ember"} and job["status"] in {"queued", "working"} for job in state["jobs"]):
                break
            await asyncio.sleep(0.01)
        revision = state["team"]["revision"]
        # Only L1 is ready, so the first free partner took it; the rest wait in the pool.
        self.assertEqual({task["id"]: task["owner"] for task in state["team"]["tasks"]},
                         {"L1": "claude", "L2": None, "D1": None, "I1": None})
        await self.service.send_message(self.room_id, "Half of L2 does not need L1; split it off so it can start now.",
                                        "codex", str(uuid4()), source="user")
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assertEqual(self.user_replies, ["codex"])
        self.assertEqual(seen.get("while_l1_working"), "working", "L2a and D1 were delivered while L1 was still running")
        tasks = {task["id"]: task for task in state["team"]["tasks"]}
        self.assertEqual({key: task["status"] for key, task in tasks.items()}, dict.fromkeys(("L1", "L2", "D1", "I1", "L2a"), "accepted"))
        # The two freed tasks went to the two free partners, in plan order and room order.
        self.assertEqual((tasks["D1"]["owner"], tasks["L2a"]["owner"]), ("codex", "ember"))
        self.assertEqual(tasks["L2a"]["write_paths"], ["l2_side.py"])
        self.assertEqual((tasks["L2"]["dependencies"], tasks["L2"]["write_paths"]), (["L1"], ["l2_core.py"]))
        self.assertEqual((tasks["D1"]["dependencies"], tasks["I1"]["dependencies"]), ([], ["L2", "L2a"]))
        self.assertEqual(state["team"]["revision"], revision, "nobody had to re-confirm")
        work = [task_id for _, task_id in self.works]
        self.assertEqual(work.count("L1"), 1, "the held task was never restarted")
        self.assertLess(work.index("L2"), work.index("I1"))
        self.assertEqual(self.workers()["L2"], "claude", "the partner who did L1 continues the chain")
        self.assertEqual([job for job in state["jobs"] if job["kind"] == "team_work" and job["status"] == "cancelled"], [])
        kinds = {event["kind"] for event in state["events"]}
        self.assertFalse({"internal_replan_requested", "internal_replan_started"} & kinds)
        self.assertNotIn("native_response_rejected", kinds)
        event = next(event for event in state["events"] if event["kind"] == "plan_adjusted")
        self.assertEqual((event["sender"], [item["task_id"] for item in event["added"]]), ("codex", ["L2a"]))
        # The partner who took the split part sees what changed and why the board looks different.
        taken = next(call for call in self.fake.calls if call["context"]["job"]["job_phase"] == "work"
                     and call["context"]["task"]["id"] == "L2a")
        self.assertEqual(taken["context"]["plan_adjustments"][0]["by"], "codex")
        # The answering partner's reply was told it may do this.
        reply = next(call for call in self.fake.calls if call["context"]["job"]["job_phase"] == "user")
        self.assertIn("adjust{type,task_id,dependencies,write_paths}", reply["prompt"])
        self.assertNotIn("answering_now", reply["context"], "one partner answering alone has nobody to agree with")
        self.assertNotIn("board_closed", reply["context"], "while work runs the board is open to this reply")

    async def test_a_reply_written_at_the_checkpoint_is_told_the_board_cannot_change(self):
        # Catches a reply that was never told the board is closed: every task is delivered and the team is at
        # its checkpoint, so a propose in this reply comes back as team_plan_locked and the whole call is
        # repeated, once per message, for work the checkpoint plans anyway.
        self.plan = [pool.plan("L1")]
        self.user_replies, self.answering, self.answers_only = [], {}, True
        released = asyncio.Event()
        ordinary = self.handler

        async def handler(agent, context, cwd):
            if context["job"]["job_phase"] == "checkpoint":
                await asyncio.wait_for(released.wait(), 10)
            return await ordinary(agent, context, cwd)
        self.fake.handler = handler
        await self.create(["claude", "codex"])
        await poll_async(lambda: self.service.store.snapshot(self.room_id)["team"]["phase"] == "checkpoint", timeout=10,
                         describe=lambda _: "the team never reached its checkpoint: "
                                            + str(self.service.store.snapshot(self.room_id)["team"]["phase"]))
        await self.service.send_message(self.room_id, "Also add a changelog entry.", "all", str(uuid4()), source="user")
        await poll_async(lambda: bool(self.user_replies), timeout=10, describe=lambda _: "nobody answered the message")
        reply = next(call for call in self.fake.calls if call["context"]["job"]["job_phase"] == "user")
        self.assertIn("board_closed", reply["context"], "the reply was not told the board is closed")
        closed = reply["context"]["board_closed"]
        self.assertEqual(closed["team_phase"], "checkpoint")
        self.assertIn("propose and adjust are rejected here as team_plan_locked", closed["instruction"])
        self.assertIn("commands:[]", closed["instruction"])
        released.set()
        await self.settle()
        kinds = [event["kind"] for event in (await self.state())["events"]]
        self.assertNotIn("native_response_rejected", kinds)

    async def test_partners_answering_the_same_message_are_told_who_else_is_and_in_what_order(self):
        # Catches two free partners each drafting a plan change for one user message without knowing
        # of each other: the later draft is returned and that whole call repeated. A partner busy
        # with other work answers later and must not be named as the one to draft.
        self.plan = [pool.plan("L1"), pool.plan("L2", dependencies=["L1"]), pool.plan("D1", dependencies=["L1"])]
        self.user_replies, self.answering, self.answers_only = [], {}, True
        self.answer_together = {"codex", "ember"}
        released = asyncio.Event()

        async def until():
            return released.is_set()
        self.holds["L1"] = until
        await self.create(["claude", "codex", "ember"])
        def others_free():
            jobs = self.service.store.snapshot(self.room_id)["jobs"]
            return ("claude", "L1") in self.works and not any(
                job["provider"] in {"codex", "ember"} and job["status"] in {"queued", "working"} for job in jobs)
        # Both waits fail by name when they run out: sending while a partner is still busy would
        # leave that partner out of the answer and show up later as a wrong list.
        await poll_async(others_free, timeout=5, describe=lambda _: "codex and ember never became free while claude held L1")
        await self.service.send_message(self.room_id, "Can any of this start earlier?", "all", str(uuid4()), source="user")
        await poll_async(lambda: {"codex", "ember"} <= set(self.answering), timeout=5,
                         describe=lambda _: f"answering so far: {self.answering}")
        self.assertEqual({key: self.answering.get(key) for key in ("codex", "ember")},
                         {"codex": ["codex", "ember"], "ember": ["codex", "ember"]})
        released.set()
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assertNotIn("native_response_rejected", {event["kind"] for event in state["events"]})


if __name__ == "__main__":
    unittest.main()
