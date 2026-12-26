"""One rule over many boards: work that someone here can do is handed out, or the room says what it waits for.

The real case behind it: five image tasks were ready, every Codex session was out of quota, Claude
was free, and the room stopped as team_plan_stalled on each continue for hours. An image task Codex
already held moved to Claude in that same room; one nobody had taken did not. Each earlier fix of
this kind covered the one board that had just failed. These cases draw boards instead: who is in the
room, what each task needs, what depends on what, which files are shared, and who runs out of quota
when. Every board must end in one of the ends named in `check`; anything else is a board the
host leaves stuck. Fictional project, real SQLite and the real job loop; only the native transport
is synthetic (see test_task_pool).
"""
import random
import unittest

from local_agent_coordinator.room_store import RoomError
import test_task_pool as pool

# What each partner's own tool can do, written out here, not read from the registry under test.
CAN = {"claude": {"text", "python"}, "third": {"text", "python"}, "codex": {"text", "python", "image"},
       "scribe": {"text"}}
SEEDS = range(24)
# Boards the host is known to leave stuck, each with what happens. A board that starts to pass fails
# here as an unexpected success, so its entry is taken out with the fix.
KNOWN_STUCK = {}


def board(seed):
    """A room, a plan and at most one partner that runs out of quota part-way."""
    rng = random.Random(seed)
    members = rng.sample(sorted(CAN), rng.choice((2, 3, 3, 4)))
    if not {"claude", "third", "codex"} & set(members):
        members[0] = "claude"  # someone must be able to plan Python work
    offered = sorted(set().union(*(CAN[member] for member in members)))
    tasks, shared = [], ["shared.py", "notes.md"]
    for number in range(1, rng.randint(2, 5) + 1):
        earlier = [task["id"] for task in tasks]
        tasks.append(pool.plan(
            f"T{number}", capability=rng.choice(offered),
            dependencies=rng.sample(earlier, rng.randint(0, min(2, len(earlier)))),
            paths=[rng.choice(shared)] if rng.random() < 0.3 else [f"T{number}.out"]))
    leaves = rng.choice(members) if rng.random() < 0.7 else None
    return members, tasks, leaves, rng.choice([task["id"] for task in tasks])


class BoardAlwaysMoves(pool.PoolService):
    # The pool's own cases run in test_task_pool; here only the drawn boards.
    locals().update({name: None for name in dir(pool.PoolService) if name.startswith("test_")})

    async def run_board(self, seed):
        members, self.plan, leaves, after = board(seed)

        async def guard(asked):
            # `leaves` finds its quota gone at the first call after task `after` is settled.
            if leaves in asked and self.room_id is not None and (await self.statuses()).get(after) in {"accepted", "self_checked"}:
                raise RoomError("agent_quota_exhausted")
        self.service._guard_availability = guard
        await self.create(members)
        await self.settle()
        self.check(seed, members, leaves, await self.state())

    def check(self, seed, members, leaves, state):
        said = f"seed {seed}: {members}, {leaves} leaves, plan {self.plan}"
        team, objective = state["team"], state["objective"]
        self.assertEqual([job["id"] for job in state["jobs"] if job["status"] in {"queued", "working"}], [], said)
        if objective["status"] == "complete":
            return
        tasks = {task["id"]: task for task in team["tasks"]}
        said += f"\nstopped as {team.get('stop_reason')}: " + str({key: (task["status"], task["owner"]) for key, task in tasks.items()})
        retired = set(objective.get("retired_partners") or {})
        here = [member for member in members if member not in retired]
        if team.get("stop_reason") == "all_partners_quota_exhausted":
            # Catches a room that calls everyone gone while a partner is still here.
            self.assertEqual(here, [], said)
            return
        outcome = state["collaboration"]["outcome"]
        if outcome.get("waiting_on") == "reviewer":
            # One partner is left and no second session of it can be opened: its result waits for someone
            # else, and the room says so. Catches that said while another partner here could review.
            self.assertEqual(len(here), 1, said)
            unreviewed = [task for task in tasks.values() if task["status"] == "review"]
            self.assertTrue(unreviewed, said)
            for task in unreviewed:
                self.assertEqual((task["owner"], task["reviewer"]), (here[0], None), said)
                self.assertIn(task["title"], outcome["reason"], said)
            return
        # Catches every other end: a board frozen under a reason that names nothing to wait for.
        self.assertEqual(team.get("stop_reason"), "team_plan_stalled", said)
        done = {"accepted", "self_checked"}
        ready = [task for task in tasks.values() if task["owner"] is None and task["status"] not in done
                 and all(tasks[value]["status"] in done for value in task["dependencies"])]
        # Catches the stop this file is named for: a ready task that a partner still here could take.
        # Nobody can only when no partner in the room has what the task needs.
        for task in ready:
            self.assertFalse(any(task["capability"] in CAN[member] for member in members), said + f"\n{task['id']} is ready")
        self.assertTrue(ready, said)


def _case(seed):
    async def test(self):
        await self.run_board(seed)
    return test


for _seed in SEEDS:
    setattr(BoardAlwaysMoves, f"test_board_{_seed:02d}_is_handed_out_or_says_what_it_waits_for",
            unittest.expectedFailure(_case(_seed)) if _seed in KNOWN_STUCK else _case(_seed))
