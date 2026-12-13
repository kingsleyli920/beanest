"""A call the model service ended with an error does not leave the room waiting.

With another partner free to take the task and nothing of the call left in its
owner's private tree, the task moves to that partner at once. Otherwise the
same call goes on in its own session after a pause that grows with each try;
only after the last try is the failure the room's to handle as before.

Fictional project, real SQLite and the real job loop; only the native transport
is synthetic (see test_task_pool).
"""
import json
from unittest.mock import patch

from local_agent_coordinator import room_service
import test_task_pool as pool

plan = pool.plan


class ProviderErrorRetry(pool.PoolService):
    # The pool's own cases run in test_task_pool; here only the cases below.
    locals().update({name: None for name in dir(pool.PoolService) if name.startswith("test_")})

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.pauses = []
        patcher = patch.object(room_service, "_provider_retry_delay", lambda attempt: self.pauses.append(attempt) or 0, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.failures = 1           # how many work calls the service error ends
        self.keep_edits = True      # whether the ended call leaves its edits in the owner's tree
        self.diagnostic = {"reason": "provider_error", "http_status": 529}   # the service was overloaded
        self.cut_sessions, self.work_calls = [], []   # work_calls: (partner, session resumed, prompt)
        inner = self.service.native_invoke

        async def transport(agent, prompt, cwd, session_id=None, timeout=None, **options):
            context = json.loads(prompt.split("CONTEXT DATA:\n", 1)[1])
            result = await inner(agent, prompt, cwd, session_id=session_id, timeout=timeout, **options)
            if context["job"]["job_phase"] != "work":
                return result
            self.work_calls.append((context["self"], session_id, prompt))
            if len(self.cut_sessions) >= self.failures:
                return result
            self.cut_sessions.append(result["session_id"])
            if not self.keep_edits:
                for path in context["task"]["write_paths"]:
                    (cwd / path).unlink()
            native = {**result["native_execution"], "exit_code": 1,
                      **({"tool_calls": 2, "tool_results": 2, "side_effects_possible": True} if self.keep_edits
                         else {"tool_calls": 0, "tool_results": 0, "side_effects_possible": False}),
                      **({"failure_diagnostic": self.diagnostic} if self.diagnostic else {})}
            return {**result, "status": "failed", "failure_code": "native_provider_error", "text": "", "native_execution": native}
        self.service.native_invoke = transport

    async def kinds(self, state=None):
        state = state or await self.state()
        return [(event["kind"], event.get("code")) for event in state["events"]]

    async def test_a_task_whose_call_left_nothing_goes_to_a_free_partner_at_once(self):
        # Catches the room waiting on one partner's failing model service (44 hours in one room)
        # while another partner sat idle and could have taken the task.
        self.plan = [plan("T1")]
        self.keep_edits = False
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        first = self.work_calls[0][0]
        other = {"claude": "codex", "codex": "claude"}[first]
        self.assertEqual([partner for partner, _, _ in self.work_calls], [first, other])
        moved = [event for event in state["events"] if event["kind"] == "task_taken_over"]
        self.assertEqual([(event["task_id"], event["previous_owner"], event["owner"], event["code"]) for event in moved],
                         [("T1", first, other, "native_provider_error")])
        self.assertEqual(self.pauses, [], "nobody waited on the failing service")
        kinds = await self.kinds(state)
        self.assertNotIn("objective_stopped", [kind for kind, _ in kinds])
        self.assertEqual([(job["provider"], job["status"], job["error"]) for job in state["jobs"] if job["error"]],
                         [(first, "failed", "native_provider_error")])
        self.assertEqual({task["id"]: (task["status"], task["owner"]) for task in state["team"]["tasks"]},
                         {"T1": ("accepted", other)})
        self.assertEqual(state["current_run"]["number"], 1, "no new run was started")

    async def test_a_call_that_left_edits_goes_on_in_its_own_session_after_a_pause(self):
        # Catches the whole room stopping for a service error that a short wait would outlast, and
        # the task being handed to someone who cannot see the edits the call already made.
        self.plan = [plan("T1")]
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        self.assertEqual(len(self.work_calls), 2)
        (owner, _, first), (again, session, second) = self.work_calls
        self.assertEqual((again, session), (owner, self.cut_sessions[0]), "the same partner went on in the same session")
        self.assertTrue(second.startswith(room_service.PROVIDER_ERROR_NOTICE))
        self.assertEqual(second[len(room_service.PROVIDER_ERROR_NOTICE):], first, "the task itself was given again unchanged")
        self.assertEqual(self.pauses, [1])
        kinds = await self.kinds(state)
        self.assertEqual([code for kind, code in kinds if kind == "partner_call_retry"], ["provider_error", "provider_resumed"])
        self.assertNotIn("objective_stopped", [kind for kind, _ in kinds])
        self.assertEqual([kind for kind, _ in kinds].count("task_taken_over"), 0)
        self.assertEqual([job["error"] for job in state["jobs"] if job["error"]], [])

    async def test_a_service_that_keeps_failing_is_tried_three_times_with_longer_pauses(self):
        # Catches a call resumed for ever on a service that is down; after the third pause the failure
        # goes to the room's own handling, which pauses longer still before it continues.
        self.plan = [plan("T1")]
        self.failures = 99
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        self.assertEqual(self.pauses, [1, 2, 3])
        self.assertEqual(len({session for _, session, _ in self.work_calls[1:4]}), 1, "three resumes of one session")
        kinds = await self.kinds(state)
        self.assertEqual([code for kind, code in kinds if kind == "partner_call_retry"], ["provider_error", "provider_resumed"] * 3)
        self.assertIn(("objective_stopped", "native_provider_error"), kinds)
        await self.service.cancel_room(self.room_id)

    async def test_an_account_the_provider_refused_is_not_retried_in_place(self):
        # Catches pausing and resuming a call whose login was refused: the same call gets the same answer.
        self.plan = [plan("T1")]
        self.diagnostic = {"reason": "provider_auth_error"}
        self.failures = 99
        await self.create(["claude", "codex"])
        await self.settle()
        kinds = await self.kinds()
        self.assertEqual(self.pauses, [])
        self.assertEqual([code for kind, code in kinds if kind == "partner_call_retry"], [])
        await self.service.cancel_room(self.room_id)


if __name__ == "__main__":
    import unittest
    unittest.main()
