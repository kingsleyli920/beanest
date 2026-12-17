"""The room's "compact earlier" switch: off unless the user turns it on, and then every call of a
tool that has such a flag is started with it.

Defects these catch: the switch reaching a call the user never asked it for (a default that turns
itself on); the switch stored but never reaching the command line; a tool without the flag being
started with one it would refuse; a wrong window on the command line.
"""
import copy
import unittest
import unittest.mock

from local_agent_coordinator import adapters, native_adapters
from local_agent_coordinator.runtime_settings import RuntimeSettingsError, call_choice, normalized_settings
from tests import test_team_runs as runs
from tests import test_team_service as team


MEMBERS = ["claude", "codex", "kimi"]


def settings(**extra):
    return {"permission": "full_access", "members": {}, **extra}


def told(command):
    """The parts of a command line that set where the tool compacts (its hooks for a compaction are not that)."""
    return [part for part in command if "autocompact" in part or "auto_compact" in part]


class StoredSwitch(unittest.TestCase):
    def test_a_room_that_never_turned_it_on_keeps_its_old_shape(self):
        self.assertEqual(normalized_settings(settings(), MEMBERS, "build"), {
            "permission": "full_access", "effective_permission": "full_access",
            "members": {"claude": {"model": None, "effort": None}, "codex": {"model": None, "effort": None},
                        "kimi": {"model": None, "effort": None}}})

    def test_turned_off_is_stored_the_same_as_never_chosen(self):
        self.assertNotIn("compact_early", normalized_settings(settings(compact_early=False), MEMBERS, "build"))

    def test_turned_on_is_stored(self):
        self.assertIs(normalized_settings(settings(compact_early=True), MEMBERS, "build")["compact_early"], True)

    def test_anything_but_a_boolean_is_refused(self):
        for value in (1, "true", None, [True]):
            with self.subTest(value=value), self.assertRaises(RuntimeSettingsError) as raised:
                normalized_settings(settings(compact_early=value), MEMBERS, "build")
            self.assertEqual(raised.exception.code, "invalid_runtime_settings")


class WhatOneCallIsGiven(unittest.TestCase):
    def setUp(self):
        self.on = normalized_settings(settings(compact_early=True), MEMBERS, "build")
        self.off = normalized_settings(settings(), MEMBERS, "build")

    def test_off_and_no_model_passes_nothing(self):
        for adapter in ("claude", "codex", "kimi"):
            self.assertIsNone(call_choice(self.off, adapter, adapter))

    def test_on_reaches_the_tools_that_have_the_flag(self):
        for adapter in ("claude", "codex"):
            self.assertEqual(call_choice(self.on, adapter, adapter), {"model": None, "effort": None, "compact_early": True})

    def test_on_does_not_reach_a_tool_without_the_flag(self):
        self.assertIsNone(call_choice(self.on, "kimi", "kimi"))
        self.assertIsNone(call_choice(self.on, "kimi", "dsh"))

    def test_a_chosen_model_is_passed_alone_when_the_switch_is_off(self):
        chosen = normalized_settings({"permission": "full_access", "members": {"codex": {"model": "example", "effort": "high"}}},
                                     MEMBERS, "build")
        self.assertEqual(call_choice(chosen, "codex", "codex"), {"model": "example", "effort": "high"})

    def test_a_room_without_settings_passes_nothing(self):
        self.assertIsNone(call_choice(None, "codex", "codex"))


class CommandLine(unittest.TestCase):
    """The flags are the tools' own: Codex's config key, Claude Code's --autocompact."""

    def setUp(self):
        patched = [unittest.mock.patch.object(adapters, "find_codex", return_value="/bin/codex"),
                   unittest.mock.patch.object(adapters, "find_claude", return_value="/bin/claude")]
        for item in patched:
            item.start()
            self.addCleanup(item.stop)

    def test_codex_is_given_its_auto_compact_limit_before_the_prompt_marker(self):
        command = native_adapters.native_command("codex", permission="full_access", runtime_settings={"compact_early": True})
        self.assertEqual(command[-3:], ["-c", "model_auto_compact_token_limit=150000", "-"])

    def test_claude_is_given_its_auto_compact_window(self):
        command = native_adapters.native_command("claude", permission="full_access", runtime_settings={"compact_early": True})
        self.assertEqual(command[-2:], ["--autocompact", "150000"])

    def test_a_resumed_session_is_given_it_too(self):
        session = "01a27b23-cc0f-7dc1-8448-57366cea290b"
        codex = native_adapters.native_command("codex", session, permission="full_access", runtime_settings={"compact_early": True})
        self.assertIn("model_auto_compact_token_limit=150000", codex)
        self.assertLess(codex.index("resume"), codex.index("model_auto_compact_token_limit=150000"))
        claude = native_adapters.native_command("claude", session, permission="full_access", runtime_settings={"compact_early": True})
        self.assertEqual(claude[-2:], ["--autocompact", "150000"])

    def test_without_the_switch_neither_tool_is_told_anything_about_compaction(self):
        for choice in (None, {}, {"model": "example", "effort": "high"}, {"compact_early": False}):
            for agent in ("codex", "claude"):
                with self.subTest(agent=agent, choice=choice):
                    command = native_adapters.native_command(agent, permission="full_access", runtime_settings=choice)
                    self.assertFalse(told(command))

    def test_the_reply_only_command_follows_the_same_switch(self):
        self.assertEqual(adapters._command("codex", None, runtime_settings={"compact_early": True})[-3:],
                         ["-c", "model_auto_compact_token_limit=150000", "-"])
        self.assertEqual(adapters._command("claude", None, runtime_settings={"compact_early": True})[-2:],
                         ["--autocompact", "150000"])
        for agent in ("codex", "claude"):
            self.assertFalse(told(adapters._command(agent, None)))

    def test_a_switch_that_is_not_a_boolean_is_refused(self):
        for build in (lambda value: native_adapters.native_command("codex", runtime_settings={"compact_early": value}),
                      lambda value: adapters._command("codex", None, runtime_settings={"compact_early": value})):
            with self.assertRaises(ValueError):
                build("yes")


class RoomCalls(unittest.IsolatedAsyncioTestCase):
    """Through a real room: storage, scheduling and the call each partner is started with."""
    asyncSetUp = team.TeamServiceTests.asyncSetUp
    asyncTearDown = team.TeamServiceTests.asyncTearDown
    settle = team.TeamServiceTests.settle
    scenario = runs.TeamRunTests.scenario

    async def run_room(self, chosen):
        self.scenario(1)
        observed = []
        original = self.service.invoke

        async def invoke(*args, runtime_settings=None, **kwargs):
            observed.append((args[0], copy.deepcopy(runtime_settings)))
            return await original(*args, **kwargs)
        self.service.invoke = invoke
        created = await self.service.create_room("Deliver two independent modules", "all", "compact-early",
            collaboration=True, mode="python_artifacts", work_mode="build", runtime_settings=chosen)
        await self.settle()
        room = await self.service.read_room(created["room"]["id"])
        self.assertTrue(room["current_run"]["can_accept"])
        self.assertGreaterEqual(len(observed), 4)
        return room, observed

    async def test_every_call_of_a_room_with_the_switch_on_is_started_with_it(self):
        room, observed = await self.run_room({"permission": "workspace_write", "members": {}, "compact_early": True})
        self.assertIs(room["room"]["runtime_settings"]["compact_early"], True)
        self.assertEqual({agent for agent, _ in observed}, {"claude", "codex"})
        for agent, given in observed:
            self.assertEqual(given, {"model": None, "effort": None, "compact_early": True}, agent)

    async def test_no_call_of_a_room_with_the_switch_off_is_given_anything(self):
        room, observed = await self.run_room({"permission": "workspace_write", "members": {}})
        self.assertNotIn("compact_early", room["room"]["runtime_settings"])
        for agent, given in observed:
            self.assertIsNone(given, agent)


if __name__ == "__main__":
    unittest.main()
