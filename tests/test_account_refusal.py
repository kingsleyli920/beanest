"""A partner whose own account turns its calls away leaves; the others go on.

Its login, key or subscription answered 401/403. Unlike a model-service error
(test_provider_error_retry) the same call gets the same answer until the user
acts, so the host does not try that partner again: its unfinished work goes to
the others, and the room waits for the user only when nobody else is left.

Fictional project and partners, real SQLite and the real job loop; only the
native transport is synthetic (see test_task_pool).
"""
import asyncio
import json
from unittest.mock import patch
from uuid import uuid4

from local_agent_coordinator import room_service
from local_agent_coordinator.room_store import RoomError
import test_task_pool as pool
from wait_support import scaled

plan = pool.plan

SAID = "Your current subscription does not have access to this tool right now. Upgrade your plan to keep coding."


class AccountRefusal(pool.PoolService):
    # The pool's own cases run in test_task_pool; here only the cases below.
    locals().update({name: None for name in dir(pool.PoolService) if name.startswith("test_")})

    async def asyncSetUp(self):
        await super().asyncSetUp()
        delay = patch.object(room_service, "_AUTO_CONTINUE_DELAY_SECONDS", 0)
        delay.start()
        self.addCleanup(delay.stop)
        # A refused call ends the way a cut connection does; with this machine's own route
        # down for a moment the host would rightly make it again (test_connection_outage).
        self.service.route_available = lambda: True
        self.refused = set()  # partners whose own account turns every call after planning away
        self.refusals = []     # (partner, phase, task) of each call an account turned away
        self.alone = True      # refuse only once no other call of the room runs
        self.calls = []        # (partner, phase) of every call, in the order they reached the transport
        inner = self.service.native_invoke

        async def transport(agent, prompt, cwd, session_id=None, timeout=None, **options):
            context = json.loads(prompt.split("CONTEXT DATA:\n", 1)[1])
            member, phase = context["self"], context["job"]["job_phase"]
            self.calls.append((member, phase))
            if member.split("~")[0] not in self.refused or phase == "plan":
                return await inner(agent, prompt, cwd, session_id=session_id, timeout=timeout, **options)
            # Only once no other call of the room runs, so what the refusal does is not mixed
            # up with a call it would otherwise cut off.
            for _ in range(500 if self.alone else 0):
                if not self.others_running(context["job"]["id"]):
                    break
                await asyncio.sleep(0.01)
            self.refusals.append((member, phase, (context.get("task") or {}).get("id")))
            # As Kimi's wire recorded it on 2026-12-11: a 403 before any tool ran.
            return {"session_id": session_id or "session_" + str(uuid4()), "status": "failed", "usage": None,
                    "events": [], "cleanup_confirmed": True, "text": "", "failure_code": "native_provider_error",
                    "provider_said": SAID,
                    "native_execution": {"agent": agent, "permission": options["permission"], "tool_calls": 0, "tool_results": 0,
                                         "side_effects_possible": False, "cleanup_confirmed": True, "exit_code": -15,
                                         "duration_seconds": 0.01,
                                         "failure_diagnostic": {"phase": "prompt", "reason": "provider_auth_error",
                                                                "rpc_method": "session/prompt", "http_status": 403,
                                                                "prompt_sent": True}}}
        self.service.native_invoke = transport

    def others_running(self, job_id):
        with self.service.store._connection() as db:
            return db.execute("SELECT 1 FROM jobs WHERE room_id=(SELECT room_id FROM jobs WHERE id=?) AND id<>? "
                              "AND status='working' LIMIT 1", (job_id, job_id)).fetchone() is not None

    @staticmethod
    def retired(state):
        return [(event["provider"], event["code"]) for event in state["events"] if event["kind"] == "partner_retired"]

    @staticmethod
    def stops(state):
        return [event["code"] for event in state["events"] if event["kind"] == "objective_stopped"]

    async def watchdog(self, until, passes=40):
        """The service's own 2 s pass over every room, run by hand until `until(state)` holds."""
        for _ in range(passes):
            await self.service.expire_tasks()
            await self.settle()
            state = await self.state()
            if until(state):
                return state
            await asyncio.sleep(0.02)
        return await self.state()

    async def test_a_refused_account_leaves_and_the_others_finish_its_work(self):
        # Catches the whole room stopping, or the refused partner being handed work again,
        # when one of several partners' own account turns its call away.
        self.plan = [plan("T1"), plan("T2"), plan("T3")]
        self.refused = {"ember"}
        await self.create(["claude", "codex", "ember"])
        state = await self.finished()
        self.assertEqual(self.refusals, [("ember", "work", "T3")], "one refused call, never a second")
        self.assertEqual(self.retired(state), [("ember", "partner_account_refused")])
        self.assertEqual(state["objective"]["retired_partners"]["ember"]["reason"], "partner_account_refused")
        self.assertEqual(self.stops(state), [])
        self.assertNotIn("ember", set(self.workers().values()))
        self.assertEqual({task["id"]: task["status"] for task in state["team"]["tasks"]},
                         {"T1": "accepted", "T2": "accepted", "T3": "accepted"})
        moved = [(event["task_id"], event["previous_owner"]) for event in state["events"] if event["kind"] == "task_taken_over"]
        self.assertEqual(moved, [("T3", "ember")])
        # What its provider said is its own message in the room.
        said = [event["sender"] for event in state["events"] if event["kind"] == "message" and event.get("text") == SAID]
        self.assertEqual(said, ["ember"])

    async def test_with_nobody_else_the_room_waits_for_the_user_and_says_whose_account(self):
        # Catches a stop that names no partner ("stopped abnormally") and the host
        # pressing continue on a refusal only the user can clear.
        self.plan = [plan("T1")]
        self.refused = {"ember"}
        await self.create(["ember"])
        await self.settle()
        state = await self.watchdog(lambda state: False, passes=4)
        self.assertEqual((state["objective"]["status"], state["team"]["stop_reason"]), ("stopped", "native_provider_error"))
        self.assertIsNone(state["stop_kind"])
        self.assertEqual(state["account_refused_by"], "ember")
        outcome = state["collaboration"]["outcome"]
        self.assertEqual(outcome["reason"], "Ember 的账号拒绝了调用（登录失效、密钥被拒或订阅没有权限），房间里没有别的伙伴能接着做。")
        self.assertEqual(outcome["next_action"], "处理好 Ember 的账号后，说一声或点“继续”，豆窝会再试它一次。")
        self.assertEqual(self.refusals, [("ember", "work", "T1")])
        self.assertEqual([event for event in state["events"] if event["kind"] == "objective_auto_continued"], [])

    async def test_refused_while_the_others_are_out_of_quota_it_waits_for_quota_then_goes_on_without_it(self):
        # The real room of 2026-12-13: Claude out of quota, then Kimi's subscription refused
        # its call. Catches the room stopping on the refusal for good, so that Claude's quota
        # coming back changed nothing, and Kimi being tried again once the room went on.
        self.plan = [plan("T1"), plan("T2")]
        self.refused = {"ember"}
        out = {"claude"}

        async def guard(members):
            # claude plans normally and finds its quota gone when its first work call is about to start.
            if out & set(members) and self.room_id is not None and (await self.state())["team"]["phase"] == "working":
                raise RoomError("agent_quota_exhausted")
        self.service._guard_availability = guard
        await self.create(["claude", "ember"])
        await self.settle()
        state = await self.state()
        self.assertEqual(state["team"]["stop_reason"], "all_partners_quota_exhausted", state["team"])
        self.assertEqual(state["stop_kind"], "quota_wait")
        self.assertEqual({provider: entry["reason"] for provider, entry in state["objective"]["retired_partners"].items()},
                         {"claude": "agent_quota_exhausted", "ember": "partner_account_refused"})
        out.clear()  # claude's quota is back
        self.service.store.parallel_limits = lambda: {"claude": 3}
        state = await self.watchdog(lambda state: state["objective"]["status"] == "complete")
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assertEqual(len(self.refusals), 1, "the refused account was not tried again")
        self.assertEqual(set(self.workers().values()), {"claude"})
        self.assertEqual(self.stops(state), ["all_partners_quota_exhausted"])
        self.assertEqual(state["objective"]["retired_partners"]["ember"]["reason"], "partner_account_refused")

    async def test_a_room_stopped_on_a_refusal_before_this_version_goes_on_without_that_partner(self):
        # Catches a room an older version stopped on one partner's refusal (its call recorded as
        # unknown) waiting for the user for ever, though another partner can do the work.
        self.plan = [plan("T1"), plan("T2")]
        self.refused = {"ember"}
        with patch.object(room_service, "account_refused_cleanly", lambda result: False):
            await self.create(["claude", "ember"])
            await self.settle()
        stopped = await self.state()
        self.assertEqual(stopped["team"]["stop_reason"], "native_provider_error", stopped["team"])
        self.assertEqual([(job["provider"], job["status"]) for job in stopped["jobs"] if job["error"] == "native_provider_error"],
                         [("ember", "unknown")])
        # claude can carry on, so the stop does not tell the user that nobody can.
        self.assertIsNone(stopped["account_refused_by"])
        self.service.store.parallel_limits = lambda: {"claude": 3}
        state = await self.watchdog(lambda state: state["objective"]["status"] == "complete")
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assertEqual(len(self.refusals), 1, "the refused account was not tried again")
        self.assertEqual(self.retired(state), [("ember", "partner_account_refused")])
        self.assertEqual(set(self.workers().values()), {"claude"})
        self.assertEqual({task["id"]: task["owner"] for task in state["team"]["tasks"]}, {"T1": "claude", "T2": "claude"})

    async def test_an_old_refusal_stop_while_the_others_were_out_of_quota_goes_on_once_quota_is_back(self):
        # The real room exactly: stopped by an older version on Kimi's refusal while Claude was
        # out of quota. Catches it waiting for the user for ever once Claude's quota is back.
        self.plan = [plan("T1"), plan("T2")]
        self.refused = {"ember"}
        out = {"claude"}

        async def guard(members):
            if out & set(members) and self.room_id is not None and (await self.state())["team"]["phase"] == "working":
                raise RoomError("agent_quota_exhausted")
        self.service._guard_availability = guard
        with patch.object(room_service, "account_refused_cleanly", lambda result: False):
            await self.create(["claude", "ember"])
            await self.settle()
        stopped = await self.state()
        self.assertEqual(stopped["team"]["stop_reason"], "native_provider_error", stopped["team"])
        self.assertEqual({provider: entry["reason"] for provider, entry in stopped["objective"]["retired_partners"].items()},
                         {"claude": "agent_quota_exhausted"})
        out.clear()  # claude's quota is back
        self.service.store.parallel_limits = lambda: {"claude": 3}
        state = await self.watchdog(lambda state: state["objective"]["status"] == "complete")
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assertEqual(len(self.refusals), 1, "the refused account was not tried again")
        self.assertEqual(set(self.workers().values()), {"claude"})
        self.assertEqual(state["objective"]["retired_partners"]["ember"]["reason"], "partner_account_refused")

    async def test_after_the_user_speaks_the_refused_partner_is_tried_again(self):
        # Catches a refused partner kept out for the rest of the objective even after the user
        # said its account is fixed.
        self.plan = [plan("T1"), plan("T2"), plan("T3")]
        self.refused = {"ember"}
        self.alone = False    # claude's T1 is held while ember's account refuses T2
        released = asyncio.Event()

        async def until_released():
            await released.wait()
            return True
        self.holds["T1"] = until_released   # claude stays busy, so T3 waits in the pool
        await self.create(["claude", "ember"])
        deadline = asyncio.get_running_loop().time() + scaled(10)
        while asyncio.get_running_loop().time() < deadline:
            if ("ember", "partner_account_refused") in self.retired(await self.state()):
                break
            await asyncio.sleep(0.01)
        self.assertEqual(self.retired(await self.state()), [("ember", "partner_account_refused")])
        self.refused.clear()  # the user fixed its subscription
        spoke = len(self.calls)
        await self.service.send_message(self.room_id, "Ember's account is fixed now.", "all", str(uuid4()))
        self.assertNotIn("ember", (await self.state())["objective"]["retired_partners"])
        released.set()
        state = await self.finished()
        # Back in the team: the user's message reaches it, and it reviews the work claude took over.
        again = {phase for member, phase in self.calls[spoke:] if member == "ember"}
        self.assertTrue({"user", "review"} <= again, self.calls[spoke:])
        self.assertEqual(self.refusals, [("ember", "work", "T2")])
        self.assertEqual([(event["provider"], event["source"]) for event in state["events"]
                          if event["kind"] == "partner_account_retry"], [("ember", "user_message")])


if __name__ == "__main__":
    import unittest
    unittest.main()
