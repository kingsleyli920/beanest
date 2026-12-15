"""A CLI that gives up says why on stderr; the call's result carries those words.

Catches: the runner throwing stderr away, so a call the CLI refused (Codex over
its input limit) ends with nothing to say why, and is taken for a turn cut short
(protocol_turn_incomplete), which stops the whole room instead of one task.
Real runner and a real stand-in CLI process; nothing calls a model.
"""
import json

import test_native_call_survival as survival
from local_agent_coordinator import native_adapters as native

REFUSAL = 'Error: turn/start failed: Input exceeds the maximum length of 1048576 characters.'


class FailedCallSaysWhy(survival.NativeCallSurvivalTests):
    locals().update({name: None for name in dir(survival.NativeCallSurvivalTests) if name.startswith('test_')})

    async def call(self):
        return await native.invoke_native('claude', 'the prompt', self.root, permission='full_access',
                                          response_schema=survival.SCHEMA, on_activity=[].append,
                                          receipt_dir=self.receipts)

    async def test_a_cli_that_refuses_its_input_is_quoted_in_the_result(self):
        refuse = (f"print(json.dumps({{'type': 'system', 'subtype': 'init', 'session_id': {survival.SESSION!r}}}), flush=True)\n"
                  f"sys.stderr.write('warming up\\n' + {REFUSAL!r} + '\\n')\nsys.exit(1)")
        with self.make_stub(extra=refuse):
            result = await self.call()
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['failure_code'], 'cli_nonzero_exit')
        self.assertEqual(result.get('provider_said'), 'warming up\n' + REFUSAL)

    async def test_a_call_that_completes_quotes_nothing_from_stderr(self):
        self.gate.touch()
        with self.make_stub(before=1, after=1, extra="sys.stderr.write('a log line nobody asked for\\n')"):
            result = await self.call()
        self.assertEqual(result['status'], 'completed')
        self.assertNotIn('provider_said', result)

    async def test_a_cli_that_dies_after_running_a_tool_is_still_a_turn_cut_short(self):
        # exit_code 1 after the stub's tools and its closing event are cut off: the turn had begun.
        self.gate.touch()
        with self.make_stub(before=1, after=0, extra="sys.stderr.write('lost the connection\\n')", exit_code=1) as _:
            self.stub.write_text(self.stub.read_text().replace("'type': 'result'", "'type': 'ignored_result'"))
            result = await self.call()
        self.assertEqual(result['failure_code'], 'protocol_turn_incomplete')
