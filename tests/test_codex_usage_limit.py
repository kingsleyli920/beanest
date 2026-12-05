"""Codex out of plan usage is a quota stop, the way Claude's is.

The 九烛 art room: Codex's ChatGPT plan ran out mid-call. The CLI printed its usage-limit
notice as the top-level error and as the turn.failed error and exited 1; the host called
it cli_nonzero_exit, stopped the room as unknown and never handed Codex's task to Claude.
The stream below is the installed CLI's real output for that state, with a fictional
reset date. A fake CLI replays it as a real child process; no model or account is used.
"""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from local_agent_coordinator import adapters
from local_agent_coordinator import native_adapters as native
import test_native_adapters as fixtures

SESSION, SCHEMA = fixtures.SESSION, fixtures.SCHEMA
PROMPT = "Synthetic owned native quota fixture.\n"
NOTICE = ("You’ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more "
          "credits or try again at Jan 3rd, 2031 9:05 PM.")
LEGACY_NOTICE = ("Codex is ignoring 1 unrecognized configuration setting. Check for typos or deprecated settings.\n"
                 "  user (/Users/example/.codex/config.toml): `features.rmcp_client` is ignored.")


def out_of_usage(notice=NOTICE, *, tools=0):
    events = [{"type": "thread.started", "thread_id": SESSION},
              {"type": "item.completed", "item": {"id": "item_0", "type": "error", "message": LEGACY_NOTICE}},
              {"type": "turn.started"}]
    for index in range(tools):
        events += [{"type": "item.started", "item": {"id": f"tool-{index}", "type": "command_execution",
                                                      "command": "rg synthetic", "status": "in_progress"}},
                   {"type": "item.completed", "item": {"id": f"tool-{index}", "type": "command_execution",
                    "aggregated_output": "synthetic", "exit_code": 0, "status": "completed"}}]
    return events + [{"type": "error", "message": notice}, {"type": "turn.failed", "error": {"message": notice}}]


class CodexUsageLimit(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.NativeTests.setUp
    tearDown = fixtures.NativeTests.tearDown

    async def run_turn(self, events, *, exit_code=1):
        self.stub.write_text(f'''#!{sys.executable}
import json, sys
if 'status' in sys.argv:
    print('Logged in using ChatGPT')
    raise SystemExit(0)
sys.stdin.read()
for event in {events!r}:
    print(json.dumps(event), flush=True)
raise SystemExit({exit_code!r})
''')
        self.stub.chmod(0o700)
        with patch.object(adapters, "find_codex", return_value=str(self.stub)):
            return await native.invoke_native("codex", PROMPT, self.root, permission="full_access",
                                               response_schema=SCHEMA, receipt_dir=self.root / "receipts")

    async def test_the_observed_out_of_usage_turn_is_a_quota_stop_and_keeps_no_notice_text(self):
        # Catches the real stop: the turn was cli_nonzero_exit, so the room stopped instead of handing over.
        result = await self.run_turn(out_of_usage())
        self.assertEqual((result["status"], result["failure_code"]), ("failed", "subscription_limit_reached"))
        self.assertEqual(result["native_execution"]["failure_diagnostic"]["reason"], "provider_quota_exhausted")
        self.assertEqual(result["native_execution"]["exit_code"], 1)
        self.assertTrue(result["cleanup_confirmed"])
        self.assertNotIn("chatgpt.com", json.dumps(result))
        self.assertNotIn("chatgpt.com", Path(result["native_execution"]["receipt_path"]).read_text())

    async def test_a_call_that_ran_commands_before_running_out_still_names_the_quota(self):
        # The room decides from the private tree whether work changed; the adapter must not lose the cause.
        result = await self.run_turn(out_of_usage(tools=3))
        self.assertEqual(result["failure_code"], "subscription_limit_reached")
        self.assertTrue(result["native_execution"]["side_effects_possible"])

    async def test_other_plan_wordings_and_lookalikes(self):
        # Catches an over-broad match (a rate notice or appended prose read as an empty plan)
        # and an over-narrow one (Codex words the reset part by plan).
        cases = [("You've hit your usage limit. Try again later.", "subscription_limit_reached"),
                 ("You’ve hit your usage limit. To get more access now, send a request to your admin "
                  "or try again in 2 hours 5 minutes.", "subscription_limit_reached"),
                 ("We're temporarily limiting requests (not your usage limit).", "cli_nonzero_exit"),
                 (NOTICE + "\nPRIVATE appended line", "cli_nonzero_exit"),
                 ("Stream disconnected before completion.", "cli_nonzero_exit")]
        for notice, expected in cases:
            with self.subTest(notice=notice[:40]):
                result = await self.run_turn(out_of_usage(notice))
                self.assertEqual(result["failure_code"], expected)
                self.assertNotIn("PRIVATE", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
