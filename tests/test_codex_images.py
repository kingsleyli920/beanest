"""Codex makes raster images with its own CLI, so a native room that may build hands it image work.

The real case: in a native room a partner asked Codex for one redrawn sprite sheet with
request_help capability image; the host called the capability unavailable to everyone, the
request never reached Codex, and the room stopped to ask the user. Codex had drawn every other
sheet in that room with its built-in image generation. Fictional project, real SQLite and the
real job loop; only the native transport is synthetic (see test_task_pool).
"""
import unittest

from local_agent_coordinator.partner_manager import PartnerManager
from local_agent_coordinator.room_store import RoomError
from test_native_room_service import native_reply
import test_task_pool as pool

ASK = "Redraw the attack sheet with one straight axe handle; keep the eight-frame grid."


class CodexImages(pool.PoolService):
    # The pool's own cases run in test_task_pool; here only the cases below.
    locals().update({name: None for name in dir(pool.PoolService) if name.startswith("test_")})

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.contexts = []
        self.helped = []
        self.ask_to = None
        self.asked = False
        base = self.fake.handler

        async def handler(agent, context, cwd):
            self.contexts.append(context)
            phase, task = context["job"]["job_phase"], context["task"]
            if (phase == "work" and self.ask_to and task["id"] == "T1" and not self.asked
                    and context["self"] != self.ask_to):
                self.asked = True
                return native_reply(context, [{"type": "request_help", "task_id": "T1", "to": self.ask_to,
                                               "capability": "image", "text": ASK}])
            if phase == "help":
                self.helped.append(context["self"])
                return native_reply(context)
            return await base(agent, context, cwd)
        self.fake.handler = handler

    def events(self, state, kind):
        return [event for event in state["events"] if event["kind"] == kind]

    async def test_an_image_task_is_planned_and_done_by_codex(self):
        # Catches the plan being refused with team_capability_unavailable, or the task going to Claude.
        self.plan = [pool.plan("T1", capability="image", paths=["attack-v2.png"]), pool.plan("T2")]
        await self.create(["claude", "codex"])
        state = await self.finished()
        self.assertEqual(self.workers()["T1"], "codex")
        self.assertNotIn("team_capability_unavailable", [event.get("code") for event in self.events(state, "warning")])
        planning = next(context for context in self.contexts if context["job"]["job_phase"] in {"plan", "coordinate"})
        self.assertIn("image", planning["available_capabilities"])
        self.assertEqual((planning["unavailable_capabilities"], planning["image_members"]), ([], ["codex"]))

    async def test_image_help_reaches_codex_and_the_owner_goes_on(self):
        # Catches the real stop: the help request blocked as capability_unavailable and never reached Codex.
        self.plan = [pool.plan("T1"), pool.plan("T2")]
        self.ask_to = "codex"
        await self.create(["claude", "codex"])
        state = await self.finished()
        self.assertEqual(self.workers()["T1"], "claude")
        self.assertTrue(self.asked)
        self.assertEqual(self.helped, ["codex"])
        self.assertFalse(any(task.get("blocked_reason") == "capability_unavailable" for task in state["team"]["tasks"]))
        self.assertEqual(self.events(state, "objective_decision_required"), [])

    async def test_image_help_to_claude_is_still_unavailable(self):
        # Catches image help going to a partner whose own tool makes no images.
        self.plan = [pool.plan("T1", capability="image", paths=["attack-v2.png"])]
        self.ask_to = "claude"
        await self.create(["claude", "codex"])
        await self.settle()
        state = await self.state()
        task = next(task for task in state["team"]["tasks"] if task["id"] == "T1")
        self.assertEqual((task["status"], task["blocked_reason"]), ("blocked", "capability_unavailable"))
        self.assertEqual(self.helped, [])

    async def test_an_image_task_nobody_took_goes_to_a_free_partner_once_codex_is_out_of_quota(self):
        # Catches the real loop: five image tasks were ready, every Codex session had run out of quota, and the
        # room stopped as team_plan_stalled on each continue although Claude was free. An image task Codex
        # already held moved to Claude in that same room; one nobody had taken yet did not.
        self.plan = [pool.plan("T1"), pool.plan("T2", dependencies=["T1"], capability="image", paths=["attack-v2.png"])]
        async def guard(members):
            if ("codex" in members and self.room_id is not None
                    and (await self.statuses()).get("T1") == "accepted"):
                raise RoomError("agent_quota_exhausted")
        self.service._guard_availability = guard
        # A third partner is here so the result has a reviewer other than whoever made it.
        await self.create(["claude", "third", "codex"])
        state = await self.finished()
        self.assertTrue(any(event["kind"] == "partner_retired" and event["provider"] == "codex" for event in state["events"]))
        self.assertIn(self.workers()["T2"], {"claude", "third"})
        self.assertNotIn("team_plan_stalled", [event.get("code") for event in self.events(state, "warning")])

    async def test_an_image_task_waits_for_a_busy_codex_rather_than_go_to_claude(self):
        # Catches the fallback above handing image work to Claude while Codex is merely busy, not gone.
        self.plan = [pool.plan("T1", capability="image", paths=["a.png"]), pool.plan("T2", capability="image", paths=["b.png"])]
        await self.create(["claude", "codex"])
        await self.finished()
        self.assertEqual(self.workers(), {"T1": "codex", "T2": "codex"})

    async def test_a_room_without_codex_still_has_no_images(self):
        # Catches image work being offered where nobody can make it.
        self.plan = [pool.plan("T1")]
        await self.create(["claude", "third"])
        await self.finished()
        planning = next(context for context in self.contexts if context["job"]["job_phase"] in {"plan", "coordinate"})
        self.assertNotIn("image", planning["available_capabilities"])
        self.assertEqual(planning["unavailable_capabilities"], ["image"])
        self.assertNotIn("image_members", planning)


class EndpointPartners(unittest.TestCase):
    def test_a_codex_partner_on_an_api_endpoint_does_not_claim_images(self):
        # Catches image work being routed to Codex running against an arbitrary endpoint and key.
        manager = PartnerManager.__new__(PartnerManager)
        manager.base_registry = pool.default_registry()
        item = {"id": "codex-endpoint", "name": "Endpoint", "avatar": "E", "adapter": "codex", "bean_style": ""}
        self.assertIn("image", manager.base_registry.get("codex").task_capabilities)
        self.assertNotIn("image", manager.base_registry.get("claude").task_capabilities)
        self.assertNotIn("image", manager._api_spec(item).task_capabilities)


if __name__ == "__main__":
    unittest.main()
