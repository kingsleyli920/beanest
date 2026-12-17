"""The quota-saving preset in 任务选项 only fills in roles that already exist.

The page sends what the preset chose as ordinary runtime settings: a custom
role that plans, reviews and checks for the partners the user ticked, and the
built-in builder for the others. These tests take that payload as the page
sends it and run it through the real settings check, storage and job loop on
a fictional project. Only the native transport is synthetic.
"""
import unittest
from collections import Counter

from local_agent_coordinator.runtime_settings import normalized_settings
from tests import test_roles

MEMBERS = test_roles.MEMBERS  # codex, third, claude
# The role exactly as the page builds it in Chinese (quotaPresetRole in room_ui/app.js).
PLAN_REVIEW = {"id": "custom:plan-review", "name": "规划和审查",
               "duty": "写计划、审查别人交付的改动、做阶段检查，不领实现任务。",
               "abilities": ["plan", "review", "checkpoint"]}


def preset(leads):
    return {member: {"model": None, "effort": None, "role": PLAN_REVIEW if member in leads else {"id": "builder"}}
            for member in MEMBERS}


class PresetSettings(unittest.TestCase):
    def test_the_preset_payload_is_stored_as_sent(self):
        # Catches the preset's role being refused by the settings check or stored in another shape than a hand-made role.
        stored = normalized_settings({"permission": "full_access", "members": preset({"codex", "claude"})}, MEMBERS, "build")
        self.assertEqual(stored["members"], {
            "codex": {"model": None, "effort": None, "role": {"id": "custom:plan-review", "name": "规划和审查",
                      "duty": "写计划、审查别人交付的改动、做阶段检查，不领实现任务。", "abilities": ["plan", "review", "checkpoint"]}},
            "third": {"model": None, "effort": None, "role": {"id": "builder", "abilities": ["work"]}},
            "claude": {"model": None, "effort": None, "role": {"id": "custom:plan-review", "name": "规划和审查",
                       "duty": "写计划、审查别人交付的改动、做阶段检查，不领实现任务。", "abilities": ["plan", "review", "checkpoint"]}},
        })
        self.assertEqual(set(stored), {"permission", "effective_permission", "members"}, "no new top-level key")


class PresetService(unittest.IsolatedAsyncioTestCase):
    """Three partners on a fictional project, with the preset's roles, through the real job loop."""
    # Borrowed one by one, not inherited, so the role tests do not run a second time here.
    asyncSetUp = test_roles.RoleService.asyncSetUp
    asyncTearDown = test_roles.RoleService.asyncTearDown
    settle = test_roles.RoleService.settle
    handler = test_roles.RoleService.handler
    reviewers = staticmethod(test_roles.RoleService.reviewers)
    create_roles = test_roles.RoleService.create_roles
    finished_with = test_roles.RoleService.finished_with
    calls_by = test_roles.RoleService.calls_by

    async def test_ticked_partners_only_plan_and_review_and_the_other_does_all_the_work(self):
        # Catches the preset's roles being stored but a ticked partner still taking implementation work,
        # or planning and reviews going to the partner left to build.
        state = await self.finished_with(preset({"codex", "claude"}))
        calls = self.calls_by()
        self.assertEqual({task["owner"] for task in state["team"]["tasks"]}, {"third"})
        self.assertEqual({agent for agent, phase in calls if phase == "work"}, {"third"})
        self.assertIn(state["team"]["plan_author"], {"codex", "claude"})
        self.assertTrue(set(self.reviewers(state)) <= {"codex", "claude"}, self.reviewers(state))
        # The partner left to build still reads the plan once to claim from it (roles.COORDINATION), but checks nothing.
        self.assertEqual(calls[("third", "review")] + calls[("third", "checkpoint")] + calls[("third", "checkpoint_review")], 0)
        lead = next(call for call in self.fake.calls if call["context"]["self"] == "claude")
        self.assertEqual(lead["context"]["self_role"], {"id": "custom:plan-review", "abilities": ["plan", "review", "checkpoint"],
                                                        "duty": "写计划、审查别人交付的改动、做阶段检查，不领实现任务。", "name": "规划和审查"})

    async def test_one_ticked_partner_reviews_everything_two_others_build(self):
        # Catches a single ticked partner being skipped for reviews (work reviewed by another builder instead)
        # or given a task because the builders were busy.
        state = await self.finished_with(preset({"claude"}))
        calls = self.calls_by()
        self.assertEqual(state["team"]["plan_author"], "claude")
        self.assertTrue({task["owner"] for task in state["team"]["tasks"]} <= {"codex", "third"})
        self.assertEqual(calls[("claude", "work")], 0)
        self.assertEqual(Counter(self.reviewers(state)), Counter({"claude": len(state["team"]["tasks"])}))


if __name__ == "__main__":
    unittest.main()
