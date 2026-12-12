"""Partners see where a round's time went and are told to fix it themselves.

Rooms ran whole test suites for small fixes, chained independent batches over a
shared ledger and closed goals with "still slow" written down, until the user
pointed at each one. The host now hands every native partner its own clock for
the round and standing rules on check scope, shared files, pace and goal parts.
Fictional projects and partners; the service test uses real storage and the
real job loop, only the native transport is synthetic.
"""
import unittest

from local_agent_coordinator.room_prompts import (CHECK_SCOPE_RULE, GOAL_COVERAGE_RULE, PACE_INSTRUCTION,
                                                  SHARED_FILE_RULE, _pace_facts)
from tests import test_native_room_service as native
import test_task_pool as pool

plan = pool.plan


def claimed(job_id, at):
    return {"kind": "job_claimed", "job_id": job_id, "created_at": at}


def finished(job_id, at):
    return {"kind": "job_finished", "job_id": job_id, "created_at": at}


def cleaned(job_id, at):
    return {"kind": "job_cleanup", "job_id": job_id, "created_at": at}


class PaceFacts(unittest.TestCase):
    ROUND = {"id": "round-2", "created_at": 1000.0, "finished_at": None}

    def test_a_round_shows_each_tasks_calls_and_how_much_ran_at_once(self):
        # Catches minutes summed wrongly per task, overlap counted as serial time,
        # and a cleanup after a finish counted as a second end of the same call.
        roles = {"plan": {"run_id": "round-2", "phase": "plan", "task_id": None},
                 "w1": {"run_id": "round-2", "phase": "work", "task_id": "B1"},
                 "w2": {"run_id": "round-2", "phase": "work", "task_id": "B2"},
                 "r1": {"run_id": "round-2", "phase": "review", "task_id": "B1"}}
        events = [claimed("plan", 1000), finished("plan", 1300), cleaned("plan", 1301),
                  claimed("w1", 1300), claimed("w2", 1900),
                  finished("w1", 4900), cleaned("w1", 4901),
                  claimed("r1", 5300)]
        jobs = [{"id": "plan", "status": "completed"}, {"id": "w1", "status": "completed"},
                {"id": "w2", "status": "working"}, {"id": "r1", "status": "working"}]
        facts = _pace_facts(events, roles, jobs, self.ROUND, ["B1", "B2"], 8500.0)
        self.assertEqual(facts, {
            "round_minutes": 125, "minutes_any_call_running": 125, "minutes_two_or_more_at_once": 103,
            "tasks": [{"id": "B1", "calls": {"work": 1, "review": 1}, "minutes": {"work": 60, "review": 53}, "running": True},
                      {"id": "B2", "calls": {"work": 1}, "minutes": {"work": 110}, "running": True}],
            "calls_outside_tasks": {"plan": {"calls": {"plan": 1}, "minutes": {"plan": 5}}}})

    def test_rework_adds_up_and_other_rounds_and_lost_calls_stay_out(self):
        # Catches a second work call replacing the first instead of adding to it, a call from an
        # earlier round leaking in, and a call the host lost (never ended, no longer working)
        # counted as running up to now.
        roles = {"old": {"run_id": "round-1", "phase": "work", "task_id": "B1"},
                 "first": {"run_id": "round-2", "phase": "work", "task_id": "B1"},
                 "again": {"run_id": "round-2", "phase": "work", "task_id": "B1"},
                 "lost": {"run_id": "round-2", "phase": "help", "task_id": "B1"}}
        events = [claimed("old", 0), finished("old", 900),
                  claimed("first", 1000), cleaned("first", 2200),
                  claimed("lost", 2300),
                  claimed("again", 2500), finished("again", 3100)]
        jobs = [{"id": "old", "status": "completed"}, {"id": "first", "status": "failed"},
                {"id": "again", "status": "completed"}, {"id": "lost", "status": "failed"}]
        facts = _pace_facts(events, roles, jobs, {**self.ROUND, "finished_at": 3400.0}, ["B1"], 99999.0)
        self.assertEqual(facts, {"round_minutes": 40, "minutes_any_call_running": 30, "minutes_two_or_more_at_once": 0,
                                 "tasks": [{"id": "B1", "calls": {"work": 2}, "minutes": {"work": 30}}]})

    def test_a_round_with_no_calls_yet_has_no_clock(self):
        # Catches an empty clock of zeros, which reads as a round that took no time.
        self.assertIsNone(_pace_facts([], {}, [], self.ROUND, [], 2000.0))


class PaceInPartnerCalls(unittest.IsolatedAsyncioTestCase):
    settle = native.NativeRoomServiceTests.settle
    asyncTearDown = native.NativeRoomServiceTests.asyncTearDown
    create = pool.PoolService.create
    state = pool.PoolService.state
    finished = pool.PoolService.finished
    handler = pool.PoolService.handler
    other_planners_done = pool.PoolService.other_planners_done

    async def asyncSetUp(self):
        await pool.PoolService.asyncSetUp(self)

    async def test_partners_get_the_rounds_clock_and_the_standing_rules_in_every_call(self):
        # Catches the clock or a rule reaching only some calls: the rules must hold for every
        # task, and the checkpoint must see the whole round's clock to say what slowed it.
        self.plan = [plan("B1"), plan("B2", dependencies=["B1"])]
        await self.create(["claude", "codex"])
        await self.finished()
        calls = self.fake.calls
        for rule in (CHECK_SCOPE_RULE, SHARED_FILE_RULE, PACE_INSTRUCTION, GOAL_COVERAGE_RULE):
            self.assertTrue(all(rule in call["prompt"] for call in calls))
        second = next(call for call in calls if call["context"]["job"]["job_phase"] == "work"
                      and call["context"]["task"]["id"] == "B2")
        seen = {row["id"]: row["calls"] for row in second["context"]["pace"]["tasks"]}
        self.assertEqual(seen["B1"], {"work": 1, "review": 1})
        self.assertEqual(seen["B2"], {"work": 1})
        checkpoint = next(call for call in calls if call["context"]["job"]["job_phase"] == "checkpoint")
        pace = checkpoint["context"]["pace"]
        self.assertEqual([row["id"] for row in pace["tasks"]], ["B1", "B2"])
        self.assertEqual({row["id"]: row["calls"] for row in pace["tasks"]},
                         {"B1": {"work": 1, "review": 1}, "B2": {"work": 1, "review": 1}})
        self.assertIn("plan", pace["calls_outside_tasks"])
        self.assertTrue(all(row.get("running") is None for row in pace["tasks"]))

    async def test_the_planner_is_told_a_lane_cap_is_not_a_dependency(self):
        # Catches a planner chaining batches to keep "at most three at once": the host already runs one task per
        # free member, and the chain left the lane that finished first idle until one named batch was done.
        self.plan = [plan("B1")]
        await self.create(["claude", "codex"])
        await self.finished()
        planning = next(call for call in self.fake.calls if call["context"]["job"]["job_phase"] == "plan")
        self.assertIn("Nor is a cap on how many tasks run at once, unless it is lower than the number of members",
                      planning["prompt"])


if __name__ == "__main__":
    unittest.main()
