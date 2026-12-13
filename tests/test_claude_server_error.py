"""Claude Code's own report that the model service failed is the room's model-service error.

The host retries a call the model service ended with an error, or hands its task to a
free partner, only on a provider_error diagnosis. Kimi and DSH gave one; a Claude turn
ended by an overloaded or failing service came back as cli_nonzero_exit, which the room
stops on instead.

Claude Code labels such a turn in typed stream-json fields, never only in prose: the
assistant message that reports it carries error "server_error" (or "overloaded"), and the
terminal result carries api_error_status, the HTTP status of the error that ended the
turn. Only those fields are read here. A fake CLI replays the stream as a real child
process; no model or account is used. The error prose carries PRIVATE markers that must
not leave the parser.
"""
import json
import sys
import unittest
import uuid
from unittest.mock import patch

from local_agent_coordinator import adapters
from local_agent_coordinator import native_adapters as native
from local_agent_coordinator.room_service import RoomService
import test_native_adapters as fixtures
from test_claude_limit_wording import OBSERVED

SID, SCHEMA = fixtures.SESSION, fixtures.SCHEMA
PROMPT = "Synthetic owned native server error fixture.\n"


def turn(*, label="server_error", status=529, api_error_flag=True, terminal_reason="api_error",
         sidechain=False, recovered=False, retries=True):
    events = [{"type": "system", "subtype": "init", "session_id": SID}]
    if retries:
        events.append({"type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 10,
                       "retry_delay_ms": 500, "error_status": status, "error_category": "overloaded",
                       "session_id": SID})
    if label is not None:
        error = {"type": "assistant", "uuid": str(uuid.uuid4()), "session_id": SID,
                 "parent_tool_use_id": "toolu_child" if sidechain else None,
                 "message": {"role": "assistant", "content": [
                     {"type": "text", "text": "API Error: PRIVATE service said no, request req_PRIVATE"}]},
                 "error": label}
        if api_error_flag:
            error["isApiErrorMessage"] = True
        events.append(error)
    if recovered:
        events.append({"type": "assistant", "uuid": str(uuid.uuid4()), "session_id": SID,
                       "parent_tool_use_id": None, "message": {"role": "assistant", "content": [
                           {"type": "text", "text": "Working on it."}]}})
    result = {"type": "result", "subtype": "success", "is_error": True, "session_id": SID,
              "result": "API Error: PRIVATE service said no"}
    if status is not None:
        result["api_error_status"] = status
    if terminal_reason is not None:
        result["terminal_reason"] = terminal_reason
    return events + [result]


class ClaudeServerError(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.NativeTests.setUp
    tearDown = fixtures.NativeTests.tearDown

    async def run_turn(self, events, *, exit_code=1):
        self.stub.write_text(f'''#!{sys.executable}
import json, sys
if 'status' in sys.argv:
    print(json.dumps({{'loggedIn': True, 'authMethod': 'claude.ai', 'apiProvider': 'firstParty', 'subscriptionType': 'max'}}))
    raise SystemExit(0)
sys.stdin.read()
for event in {events!r}:
    print(json.dumps(event), flush=True)
raise SystemExit({exit_code!r})
''')
        self.stub.chmod(0o700)
        with patch.object(adapters, "find_claude", return_value=str(self.stub)):
            return await native.invoke_native("claude", PROMPT, self.root, permission="full_access",
                                               response_schema=SCHEMA, receipt_dir=self.root / "receipts")

    async def test_a_turn_the_service_ended_with_its_own_error_is_a_model_service_error(self):
        # Catches the observed gap: these turns came back as cli_nonzero_exit (or, on exit 0,
        # protocol_turn_incomplete) with no diagnosis, so the room stopped instead of retrying.
        cases = [("overloaded, both labels", dict(), 1, 529),
                 ("5xx status on the result alone", dict(label=None, status=500), 1, 500),
                 ("label alone, a CLI without the status field", dict(status=None, terminal_reason=None), 1, None),
                 ("label without isApiErrorMessage", dict(api_error_flag=False, status=503), 1, 503),
                 ("capacity label", dict(label="overloaded", status=None), 1, None),
                 ("exit 0", dict(), 0, 529)]
        for name, shape, exit_code, http_status in cases:
            with self.subTest(name):
                result = await self.run_turn(turn(**shape), exit_code=exit_code)
                self.assertEqual((result["status"], result["failure_code"], result["text"]),
                                 ("failed", "native_provider_error", ""))
                expected = {"phase": "prompt", "reason": "provider_error", "prompt_sent": True}
                if http_status is not None:
                    expected["http_status"] = http_status
                self.assertEqual(result["native_execution"]["failure_diagnostic"], expected)
                self.assertTrue(RoomService._model_service_error(result), "the room's retry gate reads it")
                self.assertTrue(result["cleanup_confirmed"])
                receipt = (self.root / "receipts").glob("*")
                self.assertNotIn("PRIVATE", json.dumps(result))
                self.assertFalse(any("PRIVATE" in path.read_text() for path in receipt if path.is_file()))

    async def test_errors_that_are_not_the_service_failing_keep_their_own_paths(self):
        # Catches a match widened to the partner's account, rate or quota, a refused request,
        # a connection that dropped with no status, a subagent's error or a turn that recovered.
        cases = [("rate limit", dict(label="rate_limit", status=429)),
                 ("login", dict(label="authentication_failed", status=401)),
                 ("refused request", dict(label="invalid_request", status=400)),
                 ("dropped connection, no status", dict(label="unknown", status=None, terminal_reason=None)),
                 ("subagent's server error", dict(sidechain=True, status=None, terminal_reason=None)),
                 ("recovered after the error", dict(recovered=True, status=None, terminal_reason=None)),
                 ("another terminal reason", dict(terminal_reason="max_turns")),
                 ("server label with a client status", dict(status=429))]
        for name, shape in cases:
            with self.subTest(name):
                result = await self.run_turn(turn(**shape))
                self.assertEqual(result["status"], "failed")
                self.assertNotEqual(result["failure_code"], "native_provider_error")
                self.assertNotIn("failure_diagnostic", result["native_execution"])
                self.assertFalse(RoomService._model_service_error(result))

    async def test_a_subscription_limit_stays_a_quota_stop(self):
        # Catches the server classification overriding the more specific quota handoff: here
        # the result's status alone would read as a service error.
        notice = OBSERVED[2]
        events = [{"type": "system", "subtype": "init", "session_id": SID},
                  {"type": "assistant", "session_id": SID, "isApiErrorMessage": True, "error": "rate_limit",
                   "message": {"role": "assistant", "content": [{"type": "text", "text": notice}]}},
                  {"type": "result", "subtype": "success", "is_error": True, "session_id": SID, "result": notice,
                   "api_error_status": 529}]
        result = await self.run_turn(events)
        self.assertEqual(result["failure_code"], "subscription_limit_reached")
        self.assertEqual(result["native_execution"]["failure_diagnostic"]["reason"], "provider_quota_exhausted")


if __name__ == "__main__":
    unittest.main()
