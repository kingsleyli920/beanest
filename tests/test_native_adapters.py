"""Real subprocess protocol/cleanup tests; no model calls or account reads."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from local_agent_coordinator import native_adapters as native

SESSION = '42619ac2-4bfa-446c-a773-5193109566ae'
FINAL = {'message': 'done', 'action': 'finish'}
SCHEMA = {'type': 'object', 'properties': {'message': {'type': 'string'},
          'action': {'type': 'string'}}, 'required': ['message', 'action'],
          'additionalProperties': False}


def codex_events():
    return [
        {'type': 'thread.started', 'thread_id': SESSION},
        {'type': 'turn.started'},
        {'type': 'item.started', 'item': {'id': 't1', 'type': 'command_execution',
         'command': 'echo SECRET_API_KEY', 'status': 'in_progress'}},
        {'type': 'item.completed', 'item': {'id': 't1', 'type': 'command_execution',
         'aggregated_output': 'PRIVATE_TOOL_OUTPUT', 'exit_code': 0, 'status': 'completed'}},
        {'type': 'item.completed', 'item': {'id': 'a1', 'type': 'agent_message',
         'text': json.dumps(FINAL)}},
        {'type': 'turn.completed', 'usage': {'input_tokens': 11, 'output_tokens': 7}},
    ]


class NativeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.stub = self.root / 'stub'

    def tearDown(self):
        self.tmp.cleanup()

    def make_stub(self, events, *, agent='codex', before='', after='', auth=True):
        auth_body = ("print('Logged in using ChatGPT'); sys.exit(0)" if agent == 'codex' else
            "print(json.dumps({'loggedIn':True,'authMethod':'claude.ai','apiProvider':'firstParty','subscriptionType':'max'})); sys.exit(0)")
        if not auth:
            auth_body = "print('unconfirmed'); sys.exit(1)"
        content = f'''#!{sys.executable}
import json, os, sys, time, subprocess
if 'status' in sys.argv:
    {auth_body}
{before}
for event in {events!r}:
    print(json.dumps(event), flush=True)
{after}
'''
        self.stub.write_text(content)
        self.stub.chmod(0o700)
        return patch.object(native.adapters, 'find_' + agent, return_value=str(self.stub))

    async def test_codex_tool_stream_and_structured_final_real_process(self):
        observed = []
        with self.make_stub(codex_events()):
            result = await native.invoke_native('codex', 'hello', self.root,
                permission='full_access', response_schema=SCHEMA, on_activity=observed.append,
                receipt_dir=self.root / 'private')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(json.loads(result['text']), FINAL)
        self.assertEqual(result['usage']['input_tokens'], 11)
        self.assertEqual([e['state'] for e in observed], ['started', 'completed'])
        self.assertEqual(observed[-1]['exit_code'], 0)
        self.assertNotIn('SECRET', json.dumps(result['events']))
        self.assertNotIn('PRIVATE_TOOL_OUTPUT', json.dumps(result))
        evidence = result['native_execution']
        self.assertEqual((evidence['tool_calls'], evidence['tool_results']), (1, 1))
        self.assertTrue(evidence['cleanup_confirmed'])
        self.assertTrue(evidence['side_effects_possible'])
        path = Path(evidence['receipt_path'])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertIn('PRIVATE_TOOL_OUTPUT', path.read_text())

    async def test_claude_tool_result_actual_not_assistant_claim(self):
        events = [
            {'type': 'system', 'subtype': 'init', 'session_id': SESSION},
            {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'a',
                'name': 'Bash', 'input': {'command': 'private command'}}]}},
            {'type': 'user', 'message': {'content': [{'type': 'tool_result',
                'tool_use_id': 'a', 'content': 'private result', 'is_error': True}]}},
            {'type': 'result', 'subtype': 'success', 'session_id': SESSION,
                'structured_output': FINAL, 'usage': {'input_tokens': 3}},
        ]
        with self.make_stub(events, agent='claude'):
            result = await native.invoke_native('claude', 'hello', self.root,
                permission='full_access', response_schema=SCHEMA)
        self.assertEqual(result['status'], 'completed')
        self.assertTrue(result['events'][-1]['is_error'])
        self.assertEqual(result['events'][-1]['state'], 'failed')
        self.assertTrue(result['cleanup_confirmed'])
        self.assertNotIn('private command', json.dumps(result))

    async def test_failed_codex_command_can_be_repaired_before_turn_success(self):
        events = codex_events()
        events[3]['item']['exit_code'] = 1
        events[4:4] = [
            {'type': 'item.started', 'item': {'id': 't2', 'type': 'command_execution',
                'command': 'corrected command', 'status': 'in_progress'}},
            {'type': 'item.completed', 'item': {'id': 't2', 'type': 'command_execution',
                'aggregated_output': 'corrected result', 'exit_code': 0, 'status': 'completed'}},
        ]
        observed = []
        with self.make_stub(events):
            result = await native.invoke_native('codex', 'hello', self.root,
                permission='full_access', response_schema=SCHEMA, on_activity=observed.append)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(json.loads(result['text']), FINAL)
        self.assertEqual([event['state'] for event in observed],
                         ['started', 'failed', 'started', 'completed'])
        self.assertEqual((observed[1]['exit_code'], observed[1]['is_error']), (1, True))
        self.assertEqual((observed[3]['exit_code'], observed[3]['is_error']), (0, False))
        self.assertEqual((result['native_execution']['tool_calls'],
                          result['native_execution']['tool_results']), (2, 2))
        self.assertTrue(result['cleanup_confirmed'])

    async def test_a_command_that_keeps_failing_the_same_way_never_ends_the_call(self):
        # Catches the host ending a turn the native tool itself would let run:
        # waiting on a check that fails until something finishes, or retrying
        # a failing test, is the model's own business.
        for agent in ('codex', 'claude'):
            events = ([codex_events()[0], {'type': 'turn.started'}] if agent == 'codex' else
                      [{'type': 'system', 'subtype': 'init', 'session_id': SESSION}])
            for index in range(6):
                identifier = 'same-' + str(index)
                if agent == 'codex':
                    events += [
                        {'type': 'item.started', 'item': {'id': identifier, 'type': 'command_execution',
                            'command': 'same failing command', 'status': 'in_progress'}},
                        {'type': 'item.completed', 'item': {'id': identifier,
                            'type': 'command_execution', 'status': 'completed',
                            'exit_code': 1, 'aggregated_output': 'same actual failure'}},
                    ]
                else:
                    events += [
                        {'type': 'assistant', 'message': {'content': [{'type': 'tool_use',
                            'id': identifier, 'name': 'Bash',
                            'input': {'command': 'same failing command'}}]}},
                        {'type': 'user', 'message': {'content': [{'type': 'tool_result',
                            'tool_use_id': identifier, 'is_error': True,
                            'content': 'same actual failure'}]}},
                    ]
            events += (codex_events()[-2:] if agent == 'codex' else [
                {'type': 'result', 'subtype': 'success', 'is_error': False, 'session_id': SESSION,
                 'result': json.dumps(FINAL), 'structured_output': FINAL,
                 'usage': {'input_tokens': 1, 'output_tokens': 1}}])
            with self.subTest(agent=agent), self.make_stub(events, agent=agent):
                result = await asyncio.wait_for(native.invoke_native(agent, 'hello', self.root,
                    permission='full_access', response_schema=SCHEMA), 5)
                self.assertEqual(result['status'], 'completed', result.get('failure_code'))
                self.assertEqual((result['native_execution']['tool_calls'],
                                  result['native_execution']['tool_results']), (6, 6))
        # The switch that used to end such a turn is gone, not merely unused.
        with self.assertRaises(TypeError):
            await native.invoke_native('codex', 'hello', self.root, progress_fingerprint=lambda: '0' * 64)

    async def test_structured_format_result_is_not_an_execution_or_final_source(self):
        events = [
            {'type': 'system', 'subtype': 'init', 'session_id': SESSION},
            {'type': 'assistant', 'message': {'content': [{'type': 'tool_use',
                'id': 'format-1', 'name': 'StructuredOutput',
                'input': {'message': 'DO_NOT_STORE_FORMAT_INPUT'}}]}},
            {'type': 'user', 'message': {'content': [{'type': 'tool_result',
                'tool_use_id': 'format-1', 'content': 'DO_NOT_STORE_FORMAT_RESULT',
                'is_error': False}]}},
            {'type': 'result', 'subtype': 'success', 'session_id': SESSION,
                'structured_output': FINAL},
        ]
        with self.make_stub(events, agent='claude'):
            result = await native.invoke_native('claude', 'hello', self.root,
                response_schema=SCHEMA, receipt_dir=self.root / 'private')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(json.loads(result['text']), FINAL)
        evidence = result['native_execution']
        self.assertEqual((evidence['tool_calls'], evidence['tool_results']), (0, 0))
        self.assertFalse(evidence['side_effects_possible'])
        self.assertTrue(result['cleanup_confirmed'])
        self.assertNotIn('DO_NOT_STORE', Path(evidence['receipt_path']).read_text())
        self.assertFalse(any(event['type'] == 'native_tool' for event in result['events']))

    async def test_a_result_for_a_tool_never_seen_is_skipped_and_counts_nothing(self):
        # Catches two defects: a tool result this parser cannot match ending a
        # call that then finished normally, and such a result being counted as
        # a completed tool or treated as proof that nothing ran.
        events = [
            {'type': 'system', 'subtype': 'init', 'session_id': SESSION},
            {'type': 'user', 'message': {'content': [{'type': 'tool_result',
                'tool_use_id': 'unmatched', 'content': 'not an established format tool'}]}},
            {'type': 'result', 'subtype': 'success', 'session_id': SESSION,
                'structured_output': FINAL},
        ]
        with self.make_stub(events, agent='claude'):
            result = await native.invoke_native('claude', 'hello', self.root, response_schema=SCHEMA)
        self.assertEqual((result['status'], result.get('failure_code')), ('completed', None))
        self.assertEqual(json.loads(result['text']), {'message': 'done', 'action': 'finish'})
        evidence = result['native_execution']
        self.assertEqual((evidence['tool_calls'], evidence['tool_results']), (0, 0))
        self.assertTrue(evidence['side_effects_possible'])
        self.assertEqual([event for event in result['events'] if event['type'] == 'native_tool'], [])
        self.assertTrue(result['cleanup_confirmed'])

    async def test_official_synthetic_user_context_is_neither_execution_nor_final_output(self):
        def context(content, **extra):
            return {'type': 'user', 'message': {'role': 'user', 'content': content},
                    'session_id': SESSION, 'parent_tool_use_id': None, 'uuid': str(uuid.uuid4()),
                    'timestamp': '2026-11-01T15:21:19.838Z', 'isSynthetic': True, **extra}
        contexts = [context('DO_NOT_STORE_SYNTHETIC_SUMMARY', isReplay=False),
                    context([{'type': 'text', 'text': 'DO_NOT_STORE_SYNTHETIC_CONTEXT'}]),
                    context([{'type': 'text', 'text': 'DO_NOT_STORE_SYNTHETIC_REPLAY'}], isReplay=True)]
        # Without the synthetic-context rule this frame is plain user text the
        # parser does not read: skipped and noted, never a tool result.
        old = native._Stream('claude', True, None)
        old.identity(SESSION)
        with patch.object(native, '_claude_synthetic_user_text', return_value=False):
            await old.consume(json.dumps(contexts[1]).encode())
        self.assertIsNone(old.failure)
        self.assertEqual(old.ignored, ['native_protocol_unknown'])
        self.assertEqual((old.calls, old.results), (0, 0))
        events = [
            {'type': 'system', 'subtype': 'init', 'session_id': SESSION},
            {'type': 'system', 'subtype': 'compact_boundary', 'session_id': SESSION,
             'uuid': str(uuid.uuid4()), 'compact_metadata': {'trigger': 'auto', 'pre_tokens': 1000}},
            *contexts,
            {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'real-read',
                'name': 'Read', 'input': {'file_path': 'synthetic.txt'}}]}},
            {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'real-read',
                'content': 'ACTUAL_TOOL_RESULT'}]}},
            {'type': 'result', 'subtype': 'success', 'session_id': SESSION, 'structured_output': FINAL},
        ]
        observed = []
        with self.make_stub(events, agent='claude'):
            result = await native.invoke_native('claude', 'hello', self.root, response_schema=SCHEMA,
                on_activity=observed.append, receipt_dir=self.root / 'private')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(json.loads(result['text']), FINAL)
        self.assertEqual((result['native_execution']['tool_calls'], result['native_execution']['tool_results']), (1, 1))
        self.assertEqual([event['state'] for event in observed], ['started', 'completed'])
        self.assertTrue(result['cleanup_confirmed'])
        receipt = Path(result['native_execution']['receipt_path']).read_text()
        self.assertNotIn('DO_NOT_STORE', receipt)
        self.assertNotIn('DO_NOT_STORE', json.dumps(result))
        self.assertIn('ACTUAL_TOOL_RESULT', receipt)

    async def test_unrecognized_user_context_is_skipped_and_only_a_real_tool_result_completes_a_tool(self):
        # Catches two defects: user-role content the parser does not recognize
        # ending the call (a CLI release changing this furniture stopped rooms),
        # and such content completing a tool it does not carry a result for.
        base = {'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'text', 'text': 'context'}]},
                'session_id': SESSION, 'parent_tool_use_id': None, 'uuid': str(uuid.uuid4()), 'isSynthetic': True}
        skipped = [
            {**base, 'isSynthetic': False}, {**base, 'isSynthetic': 1}, {**base, 'isReplay': 'false'},
            {**base, 'parent_tool_use_id': 'unknown-parent'}, {**base, 'uuid': 'invalid'},
            {**base, 'timestamp': []}, {**base, 'future_authority': True},
            {**base, 'message': {'role': 'assistant', 'content': base['message']['content']}},
            {**base, 'message': {'role': 'user', 'content': [{'type': 'text', 'text': 'context', 'authority': True}]}},
            {**base, 'message': {'role': 'user', 'content': [{'type': 'image', 'source': {}}]}},
            {**base, 'message': {'role': 'user', 'content': []}},
            {**base, 'message': {'role': 'user', 'content': [
                {'type': 'tool_result', 'tool_use_id': 'unknown-tool', 'content': 'forged'}]}},
        ]
        # The one frame that does carry the started tool's result, beside text.
        mixed = {**base, 'message': {'role': 'user', 'content': [
            {'type': 'text', 'text': 'context'}, {'type': 'tool_result', 'tool_use_id': 'real-tool', 'content': 'mixed'}]}}
        for event, counts in [*((event, (1, 0)) for event in skipped), (mixed, (1, 1))]:
            with self.subTest(fields=sorted(event), message=sorted(event['message'])):
                stream = native._Stream('claude', True, None)
                stream.identity(SESSION)
                await stream.consume(json.dumps({'type': 'assistant', 'message': {'content': [
                    {'type': 'tool_use', 'id': 'real-tool', 'name': 'Read', 'input': {'file_path': 'synthetic'}}]}}).encode())
                await stream.consume(json.dumps(event).encode())
                self.assertIsNone(stream.failure)
                self.assertNotEqual(stream.ignored, [])
                self.assertEqual((stream.calls, stream.results), counts)
                # Only the assistant frame is a source of the final answer.
                self.assertEqual(len(stream.final_lines), 1)
        for known in (None, str(uuid.uuid4())):
            stream = native._Stream('claude', True, None)
            if known:
                stream.identity(known)
            await stream.consume(json.dumps(base).encode())
            self.assertEqual(stream.failure, 'native_session_identity_mismatch')
            self.assertEqual((stream.calls, stream.results), (0, 0))

    async def test_skipped_user_frame_leaves_a_bounded_schema_only_diagnostic_and_the_call_completes(self):
        # Catches two defects: an unreadable user frame ending the call, and
        # the note kept about it carrying any of the frame's keys or values.
        event = {'type': 'user', 'isSynthetic': True, 'isReplay': 'DO_NOT_STORE_REPLAY',
                 'DO_NOT_STORE_KEY': 'DO_NOT_STORE_AUTH', 'message': {'role': 'user',
                    'DO_NOT_STORE_MESSAGE_KEY': 'DO_NOT_STORE_MESSAGE_VALUE', 'content': [
                        {'type': 'text', 'text': 'DO_NOT_STORE_BODY', 'DO_NOT_STORE_BLOCK_KEY': 'DO_NOT_STORE_VALUE'},
                        {'type': ['DO_NOT_STORE_TYPE'], 'content': 'DO_NOT_STORE_CONTENT'},
                        *[{'type': 'future_secret_type', 'text': 'DO_NOT_STORE_MORE'} for _ in range(20)]]}}
        diagnostic = native._protocol_diagnostic(json.dumps(event).encode())
        self.assertEqual(diagnostic['event_fields'], ['isReplay', 'isSynthetic', 'message', 'type'])
        self.assertEqual(diagnostic['unknown_field_count'], 1)
        self.assertEqual(diagnostic['message_fields'], ['content', 'role'])
        self.assertEqual(diagnostic['content_type'], 'list')
        self.assertEqual(diagnostic['block_count'], 22)
        self.assertEqual(len(diagnostic['blocks']), 8)
        self.assertEqual(diagnostic['blocks'][0]['fields'], ['text', 'type'])
        self.assertTrue(diagnostic['isSynthetic'])
        self.assertNotIn('isReplay', diagnostic)
        self.assertNotIn('DO_NOT_STORE', json.dumps(diagnostic))
        self.assertNotIn('future_secret_type', json.dumps(diagnostic))
        with self.make_stub([{'type': 'system', 'subtype': 'init', 'session_id': SESSION}, event,
                             {'type': 'result', 'subtype': 'success', 'session_id': SESSION, 'result': 'done'}],
                            agent='claude'):
            result = await asyncio.wait_for(native.invoke_native('claude', 'hello', self.root,
                receipt_dir=self.root / 'private'), 5)
        self.assertEqual((result['status'], result.get('failure_code'), result['text']), ('completed', None, 'done'))
        self.assertEqual((result['native_execution']['tool_calls'], result['native_execution']['tool_results']), (0, 0))
        self.assertTrue(result['cleanup_confirmed'])
        receipt = Path(result['native_execution']['receipt_path']).read_text()
        self.assertNotIn('DO_NOT_STORE', receipt)
        self.assertNotIn('DO_NOT_STORE', json.dumps(result))
        rows = [json.loads(line)['data'] for line in receipt.splitlines()]
        self.assertEqual([row['type'] for row in rows], ['system', 'native_protocol_diagnostic', 'result'])
        self.assertEqual(rows[1], {**diagnostic, 'ignored': ['native_protocol_unknown']})

    async def test_claude_long_tool_heartbeat_and_known_notices_do_not_end_the_turn(self):
        events = [
            {'type': 'system', 'subtype': 'init', 'session_id': SESSION},
            {'type': 'system', 'subtype': 'informational', 'level': 'notice',
                'content': 'DO_NOT_STORE_BANNER', 'session_id': SESSION},
            {'type': 'system', 'subtype': 'thinking_tokens',
                'estimated_tokens': 10, 'estimated_tokens_delta': 10, 'session_id': SESSION},
            {'type': 'assistant', 'message': {'content': [{'type': 'tool_use',
                'id': 'bash-1', 'name': 'Bash', 'input': {'command': 'synthetic long command'}}]}},
            {'type': 'tool_progress', 'tool_use_id': 'bash-1', 'tool_name': 'Bash',
                'parent_tool_use_id': None, 'elapsed_time_seconds': 30,
                'heartbeat': True, 'session_id': SESSION},
            {'type': 'system', 'subtype': 'api_retry', 'attempt': 1, 'max_retries': 3,
                'retry_delay_ms': 1000, 'error_status': 500, 'error_category': 'server_error',
                'session_id': SESSION},
            {'type': 'system', 'subtype': 'task_updated', 'task_id': 'synthetic-task',
                'patch': {'status': 'completed'}, 'session_id': SESSION},
            {'type': 'system', 'subtype': 'files_persisted', 'files': [], 'failed': [],
                'processed_at': '2026-11-01T00:00:00Z', 'session_id': SESSION},
            {'type': 'user', 'message': {'content': [{'type': 'tool_result',
                'tool_use_id': 'bash-1', 'content': 'actual synthetic tool output', 'is_error': False}]}},
            {'type': 'result', 'subtype': 'success', 'session_id': SESSION, 'structured_output': FINAL},
        ]
        observed = []
        with self.make_stub(events, agent='claude'):
            result = await native.invoke_native('claude', 'hello', self.root,
                response_schema=SCHEMA, on_activity=observed.append, receipt_dir=self.root / 'private')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(json.loads(result['text']), FINAL)
        self.assertEqual([event['state'] for event in observed], ['started', 'running', 'completed'])
        self.assertEqual((observed[1]['elapsed_time_seconds'], observed[1]['heartbeat']), (30, True))
        self.assertEqual((result['native_execution']['tool_calls'],
                          result['native_execution']['tool_results']), (1, 1))
        self.assertTrue(result['cleanup_confirmed'])
        receipt = Path(result['native_execution']['receipt_path']).read_text()
        self.assertNotIn('DO_NOT_STORE_BANNER', receipt)
        self.assertNotIn('estimated_tokens', receipt)
        progress = [json.loads(line)['data'] for line in receipt.splitlines()
                    if json.loads(line)['data']['type'] == 'tool_progress']
        self.assertEqual(progress, [{'type': 'tool_progress', 'tool_use_id': 'bash-1',
            'tool_name': 'Bash', 'elapsed_time_seconds': 30, 'heartbeat': True}])

    async def test_progress_receipt_keeps_only_safe_diagnostics_when_stream_skips_it(self):
        # Catches: progress for a tool the parser never saw start ending the
        # call, being shown as a running tool, or leaking its extra fields.
        event = {'type': 'tool_progress', 'tool_use_id': 'unmatched-tool', 'tool_name': 'Bash',
                 'elapsed_time_seconds': 30, 'heartbeat': True,
                 'session_id': SESSION, 'prompt': 'DO_NOT_STORE_PROMPT',
                 'thinking': 'DO_NOT_STORE_THINKING', 'auth': {'token': 'DO_NOT_STORE_AUTH'}}
        receipt = native._receipt_event('claude', json.dumps(event).encode())
        self.assertEqual(set(receipt), {'type', 'tool_use_id', 'tool_name', 'elapsed_time_seconds', 'heartbeat'})
        self.assertNotIn('DO_NOT_STORE', json.dumps(receipt))
        observed = []
        stream = native._Stream('claude', False, observed.append)
        await stream.consume(json.dumps(event).encode())
        self.assertIsNone(stream.failure)
        self.assertEqual(stream.ignored, ['native_protocol_invalid'])
        self.assertEqual((stream.calls, stream.results, observed), (0, 0, []))
        self.assertTrue(stream.possible_effects)
        event.update(tool_name={'thinking': 'DO_NOT_STORE'}, elapsed_time_seconds='DO_NOT_STORE', heartbeat=1)
        receipt = native._receipt_event('claude', json.dumps(event).encode())
        self.assertEqual(receipt['invalid_fields'], ['tool_name', 'elapsed_time_seconds', 'heartbeat'])
        self.assertNotIn('DO_NOT_STORE', json.dumps(receipt))

    async def test_claude_foreground_heartbeat_suffix_binds_only_to_the_real_tool(self):
        # Installed Claude Code 2.1.316 emits foreground heartbeat IDs as
        # `${originalToolUseID}-heartbeat-${counter}`, not the original ID.
        identifier = 'toolu_synthetic'
        events = [
            {'type': 'system', 'subtype': 'init', 'session_id': SESSION},
            {'type': 'assistant', 'message': {'content': [{'type': 'tool_use',
                'id': identifier, 'name': 'Bash', 'input': {'command': 'synthetic long command'}}]}},
        ]
        for index in range(2):
            events.append({'type': 'tool_progress', 'tool_use_id': f'{identifier}-heartbeat-{index}',
                'tool_name': 'Bash', 'elapsed_time_seconds': (index + 1) * 30,
                'heartbeat': True, 'session_id': SESSION})
        events += [
            {'type': 'user', 'message': {'content': [{'type': 'tool_result',
                'tool_use_id': identifier, 'content': 'synthetic command really returned', 'is_error': False}]}},
            {'type': 'result', 'subtype': 'success', 'session_id': SESSION, 'structured_output': FINAL},
        ]
        observed = []
        with self.make_stub(events, agent='claude'):
            result = await native.invoke_native('claude', 'hello', self.root,
                response_schema=SCHEMA, on_activity=observed.append, receipt_dir=self.root / 'private')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual([event['state'] for event in observed], ['started', 'running', 'running', 'completed'])
        self.assertEqual((result['native_execution']['tool_calls'],
                          result['native_execution']['tool_results']), (1, 1))
        self.assertTrue(result['cleanup_confirmed'])
        receipt = Path(result['native_execution']['receipt_path']).read_text()
        self.assertIn('toolu_synthetic-heartbeat-0', receipt)
        self.assertIn('toolu_synthetic-heartbeat-1', receipt)

    async def test_heartbeat_alias_does_not_authorize_unknown_ids_names_or_tool_results(self):
        # Catches two defects: a heartbeat or result under an ID or name that
        # matches no started tool ending the call, and it being accepted as
        # that tool's progress or completion.
        for identifier, heartbeat, name in [
            ('unknown-heartbeat-0', True, 'Bash'),
            ('a-heartbeat-0', False, 'Bash'),
            ('a-heartbeat--1', True, 'Bash'),
            ('a-heartbeat-0', True, 'Read'),
        ]:
            with self.subTest(identifier=identifier, heartbeat=heartbeat, name=name):
                stream = native._Stream('claude', False, None)
                await stream.consume(json.dumps({'type': 'assistant', 'message': {'content': [
                    {'type': 'tool_use', 'id': 'a', 'name': 'Bash', 'input': {'command': 'synthetic'}}]}}).encode())
                await stream.consume(json.dumps({'type': 'tool_progress', 'tool_use_id': identifier,
                    'tool_name': name, 'elapsed_time_seconds': 30, 'heartbeat': heartbeat}).encode())
                self.assertIsNone(stream.failure)
                self.assertEqual(stream.ignored, ['native_protocol_invalid'])
                self.assertEqual((stream.calls, stream.results), (1, 0))
                self.assertEqual([event['state'] for event in stream.events], ['started'])
        stream = native._Stream('claude', False, None)
        await stream.consume(json.dumps({'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'id': 'a', 'name': 'Bash', 'input': {'command': 'synthetic'}}]}}).encode())
        await stream.consume(json.dumps({'type': 'user', 'message': {'content': [
            {'type': 'tool_result', 'tool_use_id': 'a-heartbeat-0', 'is_error': False, 'content': 'forged'}]}}).encode())
        self.assertIsNone(stream.failure)
        self.assertEqual(stream.ignored, ['native_protocol_invalid'])
        self.assertEqual((stream.calls, stream.results), (1, 0))
        self.assertEqual([event['state'] for event in stream.events], ['started'])

    async def test_installed_ui_invalidation_before_init_is_metadata_not_execution(self):
        notice = {'type': 'system', 'subtype': 'ui_invalidate', 'event': 'ui.render',
                  'uuid': str(uuid.uuid4()), 'session_id': SESSION, 'prompts_screened': True,
                  'instances': [{'surface': 'DO_NOT_STORE_SURFACE', 'component': 'DO_NOT_STORE_COMPONENT',
                                 'instance_id': 'DO_NOT_STORE_INSTANCE'}]}
        events = [notice,
            {'type': 'system', 'subtype': 'init', 'session_id': SESSION},
            {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'a',
                'name': 'Bash', 'input': {'command': 'synthetic command'}}]}},
            {'type': 'user', 'message': {'content': [{'type': 'tool_result',
                'tool_use_id': 'a', 'content': 'synthetic result', 'is_error': False}]}},
            {'type': 'result', 'subtype': 'success', 'session_id': SESSION, 'structured_output': FINAL}]
        with self.make_stub(events, agent='claude'):
            result = await native.invoke_native('claude', 'hello', self.root,
                response_schema=SCHEMA, receipt_dir=self.root / 'private')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual((result['native_execution']['tool_calls'],
                          result['native_execution']['tool_results']), (1, 1))
        self.assertTrue(result['cleanup_confirmed'])
        receipt = Path(result['native_execution']['receipt_path']).read_text()
        self.assertNotIn('DO_NOT_STORE', receipt)
        self.assertNotIn('prompts_screened', receipt)

    async def test_ui_invalidation_in_another_shape_is_skipped_and_identity_checks_stay(self):
        # Catches three defects: a known notice whose shape a CLI release
        # changed ending the call; such a notice being trusted (its session
        # adopted, a tool counted); and a wrong session no longer failing.
        notice = {'type': 'system', 'subtype': 'ui_invalidate', 'event': 'ui.render',
                  'uuid': str(uuid.uuid4()), 'session_id': SESSION}
        for changes in ({'event': 'Bash'}, {'prompts_screened': False},
                        {'instances': [{'surface': 'surface'}]}, {'output': 'not metadata'},
                        {'uuid': None}):
            with self.subTest(fields=sorted(changes)):
                stream = native._Stream('claude', False, None)
                await stream.consume(json.dumps({**notice, **changes}).encode())
                self.assertIsNone(stream.failure)
                self.assertEqual(stream.ignored, ['native_protocol_invalid'])
                self.assertIsNone(stream.session_id)
                self.assertEqual((stream.calls, stream.results), (0, 0))
        stream = native._Stream('claude', False, None)
        stream.identity(SESSION)
        await stream.consume(json.dumps({**notice, 'session_id': str(uuid.uuid4())}).encode())
        self.assertEqual(stream.failure, 'native_session_identity_mismatch')
        # A later, unrelated notice does not clear an identity failure.
        await stream.consume(json.dumps({'type': 'system', 'subtype': 'ui_log', 'text': 'unknown'}).encode())
        self.assertEqual(stream.failure, 'native_session_identity_mismatch')

    async def test_future_system_notice_mid_turn_keeps_the_completed_result(self):
        # Catches: Claude Code 2.1.319's {"type":"system","subtype":"notification"}
        # arriving after StructuredOutput was rejected as native_protocol_unknown,
        # discarding a finished review and stopping the room.
        notice = {'type': 'system', 'subtype': 'notification', 'session_id': SESSION,
                  'uuid': str(uuid.uuid4()), 'text': 'DO_NOT_STORE_NOTICE_BODY', 'key': 'DO_NOT_STORE_KEY'}
        events = [
            {'type': 'system', 'subtype': 'init', 'session_id': SESSION},
            {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'a',
                'name': 'Bash', 'input': {'command': 'synthetic command'}}]}},
            {'type': 'user', 'message': {'content': [{'type': 'tool_result',
                'tool_use_id': 'a', 'content': 'synthetic result', 'is_error': False}]}},
            notice,
            {'type': 'result', 'subtype': 'success', 'session_id': SESSION, 'structured_output': FINAL}]
        with self.make_stub(events, agent='claude'):
            result = await native.invoke_native('claude', 'hello', self.root,
                response_schema=SCHEMA, receipt_dir=self.root / 'private')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(json.loads(result['text']), FINAL)
        self.assertEqual((result['native_execution']['tool_calls'],
                          result['native_execution']['tool_results']), (1, 1))
        receipt = Path(result['native_execution']['receipt_path']).read_text()
        self.assertNotIn('DO_NOT_STORE', receipt)
        self.assertIn({'type': 'native_protocol_notice', 'event_type': 'system', 'event_subtype': 'notification'},
                      [json.loads(line)['data'] for line in receipt.splitlines()])

    async def test_unreadable_notices_are_skipped_but_a_forged_identity_still_fails(self):
        # Catches two defects: a notice with an unsafe label, a missing
        # subtype, a changed known shape or a new top-level type ending the
        # call; and a notice from another session no longer failing it.
        stream = native._Stream('claude', False, None)
        stream.identity(SESSION)
        await stream.consume(json.dumps({'type': 'system', 'subtype': 'notification',
                                         'session_id': str(uuid.uuid4())}).encode())
        self.assertEqual(stream.failure, 'native_session_identity_mismatch')
        for event, ignored, effects in [
                ({'type': 'system', 'subtype': 'bad label', 'session_id': SESSION}, ['native_protocol_unknown'], False),
                ({'type': 'system', 'session_id': SESSION}, ['native_protocol_unknown'], False),
                ({'type': 'system', 'subtype': 'ui_invalidate', 'event': 'Bash', 'uuid': str(uuid.uuid4()),
                  'session_id': SESSION}, ['native_protocol_invalid'], False),
                # A top-level type nobody has seen may be anything, a tool included.
                ({'type': 'future_metadata', 'subtype': 'notification'}, ['native_protocol_unknown'], True)]:
            with self.subTest(event=event):
                stream = native._Stream('claude', False, None)
                stream.identity(SESSION)
                await stream.consume(json.dumps(event).encode())
                self.assertIsNone(stream.failure)
                self.assertEqual(stream.ignored, ignored)
                self.assertEqual(stream.possible_effects, effects)
                self.assertEqual((stream.calls, stream.results), (0, 0))

    async def test_background_membership_is_metadata_and_does_not_invent_tool_results(self):
        task = {'task_id': 'background-1', 'run_id': 'run-1', 'task_type': 'local_bash',
                'description': 'DO_NOT_STORE_TASK_DESCRIPTION', 'ambient': False, 'awaited': True}
        def membership(tasks):
            return {'type': 'system', 'subtype': 'background_tasks_changed', 'tasks': tasks,
                    'uuid': str(uuid.uuid4()), 'session_id': SESSION}
        events = [
            {'type': 'system', 'subtype': 'init', 'session_id': SESSION},
            {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'bash-1',
                'name': 'Bash', 'input': {'command': 'synthetic background command', 'run_in_background': True}}]}},
            membership([task]), membership([]),
            {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'bash-1',
                'content': 'actual synthetic error result', 'is_error': True}]}},
            {'type': 'result', 'subtype': 'success', 'session_id': SESSION, 'structured_output': FINAL},
        ]
        observed = []
        with self.make_stub(events, agent='claude'):
            result = await native.invoke_native('claude', 'hello', self.root,
                response_schema=SCHEMA, on_activity=observed.append, receipt_dir=self.root / 'private')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual([event['state'] for event in observed], ['started', 'failed'])
        self.assertEqual((result['native_execution']['tool_calls'],
                          result['native_execution']['tool_results']), (1, 1))
        self.assertIsNone(result['usage'])
        self.assertTrue(result['cleanup_confirmed'])
        receipt = Path(result['native_execution']['receipt_path']).read_text()
        self.assertNotIn('DO_NOT_STORE', receipt)
        self.assertNotIn('background_tasks_changed', receipt)

    async def test_background_membership_in_another_shape_is_skipped_and_session_stays_strict(self):
        # Catches two defects: a task inventory whose shape a CLI release
        # changed ending the call, and it inventing a tool call or result.
        task = {'task_id': 'background-1', 'task_type': 'local_bash', 'description': 'synthetic'}
        event = {'type': 'system', 'subtype': 'background_tasks_changed', 'tasks': [task],
                 'uuid': str(uuid.uuid4()), 'session_id': SESSION}
        for changes in ({'tasks': 'not an array'}, {'tasks': [{}]},
                        {'tasks': [{**task, 'awaited': 'true'}]},
                        {'tasks': [{**task, 'description': {'output': 'not text'}}]},
                        {'tasks': [{**task, 'tool_result': 'not metadata'}]},
                        {'usage': {'input_tokens': 0}}, {'uuid': None}):
            with self.subTest(fields=sorted(changes)):
                stream = native._Stream('claude', False, None)
                await stream.consume(json.dumps({**event, **changes}).encode())
                self.assertIsNone(stream.failure)
                self.assertEqual(stream.ignored, ['native_protocol_invalid'])
                self.assertEqual((stream.calls, stream.results), (0, 0))
        stream = native._Stream('claude', False, None)
        stream.identity(SESSION)
        await stream.consume(json.dumps({**event, 'session_id': str(uuid.uuid4())}).encode())
        self.assertEqual(stream.failure, 'native_session_identity_mismatch')

    async def test_claude_progress_that_matches_no_started_tool_is_skipped_not_shown(self):
        # Catches two defects: progress that matches no started tool ending
        # the call, and it being shown as that tool still running.
        for identifier, name, elapsed in [('unknown', 'Bash', 30), ('a', 'Read', 30), ('a', 'Bash', -1)]:
            with self.subTest(identifier=identifier, name=name, elapsed=elapsed):
                stream = native._Stream('claude', False, None)
                await stream.consume(json.dumps({'type': 'assistant', 'message': {'content': [
                    {'type': 'tool_use', 'id': 'a', 'name': 'Bash', 'input': {'command': 'synthetic'}}]}}).encode())
                await stream.consume(json.dumps({'type': 'tool_progress', 'tool_use_id': identifier,
                    'tool_name': name, 'elapsed_time_seconds': elapsed}).encode())
                self.assertIsNone(stream.failure)
                self.assertEqual(stream.ignored, ['native_protocol_invalid'])
                self.assertEqual((stream.calls, stream.results), (1, 0))
                self.assertEqual([event['state'] for event in stream.events], ['started'])

    async def test_private_receipt_excludes_thinking_chat_and_stderr_but_keeps_tools(self):
        codex = codex_events()
        codex.insert(2, {'type': 'item.completed', 'item': {'id': 'r1', 'type': 'reasoning',
            'text': 'DO_NOT_STORE_CODEX_THINKING'}})
        codex.insert(3, {'type': 'item.completed', 'item': {'id': 'chat', 'type': 'agent_message',
            'phase': 'commentary', 'text': 'DO_NOT_STORE_CODEX_CHAT'}})
        claude = [
            {'type': 'system', 'subtype': 'init', 'session_id': SESSION,
             'apiKeySource': 'DO_NOT_STORE_INIT_DETAILS'},
            {'type': 'assistant', 'message': {'content': [
                {'type': 'thinking', 'thinking': 'DO_NOT_STORE_CLAUDE_THINKING'},
                {'type': 'redacted_thinking', 'data': 'DO_NOT_STORE_REDACTED_THINKING'},
                {'type': 'text', 'text': 'DO_NOT_STORE_CLAUDE_CHAT'},
                {'type': 'tool_use', 'id': 'a', 'name': 'Bash',
                 'input': {'command': 'echo RETAIN_TOOL_COMMAND'}}]}},
            {'type': 'user', 'message': {'content': [{'type': 'tool_result',
                'tool_use_id': 'a', 'content': 'RETAIN_ACTUAL_TOOL_OUTPUT', 'is_error': False}]}},
            {'type': 'result', 'subtype': 'success', 'session_id': SESSION,
                'structured_output': FINAL, 'result': 'DO_NOT_STORE_FINAL_CHAT'},
        ]
        for agent, events in [('codex', codex), ('claude', claude)]:
            with self.subTest(agent=agent), self.make_stub(events, agent=agent,
                    before="print('DO_NOT_STORE_RAW_STDERR',file=sys.stderr,flush=True)"):
                result = await native.invoke_native(agent, 'DO_NOT_STORE_PROMPT', self.root,
                    response_schema=SCHEMA, receipt_dir=self.root / ('private-' + agent))
            self.assertEqual(result['status'], 'completed')
            receipt = Path(result['native_execution']['receipt_path']).read_text()
            self.assertNotIn('DO_NOT_STORE', receipt)
            self.assertIn(SESSION, receipt)
            if agent == 'codex':
                self.assertIn('echo SECRET_API_KEY', receipt)
                self.assertIn('PRIVATE_TOOL_OUTPUT', receipt)
                self.assertIn('"exit_code": 0', receipt)
            else:
                self.assertIn('RETAIN_TOOL_COMMAND', receipt)
                self.assertIn('RETAIN_ACTUAL_TOOL_OUTPUT', receipt)
                self.assertIn('"is_error": false', receipt)

    async def test_assistant_passed_text_is_not_execution_evidence(self):
        events = [codex_events()[0], {'type': 'item.completed', 'item': {'id': 'a',
            'type': 'agent_message', 'text': 'Tests all passed'}}, codex_events()[-1]]
        with self.make_stub(events):
            result = await native.invoke_native('codex', 'hello', self.root)
        self.assertEqual(result['native_execution']['tool_results'], 0)
        self.assertFalse(result['native_execution']['side_effects_possible'])

    async def test_api_credentials_not_inherited(self):
        check = "assert all(k not in os.environ for k in ('OPENAI_API_KEY','ANTHROPIC_API_KEY','ANTHROPIC_BASE_URL','AWS_ACCESS_KEY_ID')); assert os.environ.get('HOME')"
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'forbidden', 'ANTHROPIC_API_KEY': 'forbidden',
                'ANTHROPIC_BASE_URL': 'https://bad.invalid', 'AWS_ACCESS_KEY_ID': 'forbidden'}):
            with self.make_stub(codex_events(), before=check):
                result = await native.invoke_native('codex', 'hello', self.root)
        self.assertEqual(result['status'], 'completed')

    async def test_full_access_call_runs_with_the_users_toolchain_environment_but_no_account_selectors(self):
        # Catches two defects: a full access call losing the variables the
        # user's build needs (JAVA_HOME, ANDROID_HOME, GODOT were stripped, so
        # project builds failed inside a call but not in a terminal), and the
        # fix letting a key, token, endpoint or login home reach the CLI.
        host = {'JAVA_HOME': '/opt/jdk-21', 'ANDROID_HOME': '/opt/android-sdk', 'GODOT': '/opt/godot',
                'NODE_AUTH_TOKEN': 'registry-token', 'OPENAI_API_KEY': 'forbidden', 'CODEX_API_KEY': 'forbidden',
                'ANTHROPIC_API_KEY': 'forbidden', 'ANTHROPIC_AUTH_TOKEN': 'forbidden',
                'ANTHROPIC_BASE_URL': 'https://bad.invalid', 'CLAUDE_CODE_USE_BEDROCK': '1',
                'CLAUDE_CONFIG_DIR': '/other/claude', 'CODEX_HOME': '/other/codex',
                'KIMI_API_KEY': 'forbidden', 'MOONSHOT_API_KEY': 'forbidden'}
        seen = self.root / 'environment.json'
        keys = sorted(host) + ['HOME']
        before = f"open({str(seen)!r}, 'w').write(json.dumps({{k: os.environ.get(k) for k in {keys!r}}}))"
        claude = [{'type': 'system', 'subtype': 'init', 'session_id': SESSION},
                  {'type': 'result', 'subtype': 'success', 'session_id': SESSION, 'structured_output': FINAL}]
        for agent, events, permission, expected in [
                ('codex', codex_events(), 'full_access', {'JAVA_HOME': '/opt/jdk-21', 'ANDROID_HOME': '/opt/android-sdk',
                    'GODOT': '/opt/godot', 'NODE_AUTH_TOKEN': 'registry-token'}),
                ('claude', claude, 'full_access', {'JAVA_HOME': '/opt/jdk-21', 'ANDROID_HOME': '/opt/android-sdk',
                    'GODOT': '/opt/godot', 'NODE_AUTH_TOKEN': 'registry-token'}),
                # A restricted call keeps its original, minimal environment.
                ('codex', codex_events(), 'workspace_write', {'JAVA_HOME': None, 'ANDROID_HOME': None,
                    'GODOT': None, 'NODE_AUTH_TOKEN': None})]:
            with self.subTest(agent=agent, permission=permission), patch.dict(os.environ, host), \
                    self.make_stub(events, agent=agent, before=before):
                result = await native.invoke_native(agent, 'hello', self.root, permission=permission,
                                                    response_schema=SCHEMA)
                self.assertEqual(result['status'], 'completed', result.get('failure_code'))
                child = json.loads(seen.read_text())
                self.assertEqual(child.pop('HOME'), os.environ['HOME'])
                self.assertEqual(child, {'OPENAI_API_KEY': None, 'CODEX_API_KEY': None, 'ANTHROPIC_API_KEY': None,
                    'ANTHROPIC_AUTH_TOKEN': None, 'ANTHROPIC_BASE_URL': None, 'CLAUDE_CODE_USE_BEDROCK': None,
                    'CLAUDE_CONFIG_DIR': None, 'CODEX_HOME': None, 'KIMI_API_KEY': None, 'MOONSHOT_API_KEY': None,
                    **expected})

    async def test_receipt_records_the_whole_call(self):
        # Catches recording that stops part way: recovery later reads the receipt to its end.
        with self.make_stub(codex_events()):
            whole = await native.invoke_native('codex', 'hello', self.root, permission='full_access',
                response_schema=SCHEMA, receipt_dir=self.root / 'whole')
        text = Path(whole['native_execution']['receipt_path']).read_text()
        self.assertEqual((text.count('native_receipt_truncated'), text.count('turn.completed')), (0, 1))

    def test_claude_is_handed_its_inbox_after_every_tool_call(self):
        # Catches the hook being dropped, pointed at a missing script, limited to some tools, or left
        # without a time limit: a partner in a long call read its inbox once and then not again for two hours.
        settings = json.loads(native._claude_settings())  # read directly: the command needs the CLI installed
        (group,) = settings['hooks']['PostToolUse']
        (hook,) = group['hooks']
        self.assertEqual((group['matcher'], hook['type'], hook['timeout']), ('*', 'command', 5))
        import shlex
        executable, isolated, script = shlex.split(hook['command'])
        self.assertEqual((executable, isolated, Path(script).name), (sys.executable, '-I', 'inbox_hook.py'))
        self.assertTrue(Path(script).is_file())

    async def test_claude_command_timers_are_process_local_and_settings_cannot_lower_them(self):
        # A command the model gives no timeout ends after an hour (the 九烛 room's hung check script
        # held a call for 26 hours under the old unlimited default); the model may still ask for longer.
        expected = {'BASH_DEFAULT_TIMEOUT_MS': '3600000', 'BASH_MAX_TIMEOUT_MS': '2147483647',
                    'CLAUDE_CODE_DISABLE_BACKGROUND_TASKS': '1'}
        events = [{'type': 'system', 'subtype': 'init', 'session_id': SESSION},
                  {'type': 'result', 'subtype': 'success', 'session_id': SESSION, 'structured_output': FINAL}]
        before = (f"expected={expected!r}; "
                  "assert {key:os.environ.get(key) for key in expected} == expected; "
                  "settings=json.loads(sys.argv[sys.argv.index('--settings')+1]); "
                  "assert (settings['apiKeyHelper'], settings['env'], sorted(settings)) == ('', expected, ['apiKeyHelper', 'env', 'hooks'])")
        inherited = {'BASH_DEFAULT_TIMEOUT_MS': '1', 'BASH_MAX_TIMEOUT_MS': '2', 'CLAUDE_CODE_DISABLE_BACKGROUND_TASKS': '0'}
        with patch.dict(os.environ, inherited):
            with self.make_stub(events, agent='claude', before=before):
                result = await native.invoke_native('claude', 'hello', self.root,
                    permission='full_access', response_schema=SCHEMA)
            self.assertEqual(result['status'], 'completed')
            self.assertEqual(result['native_execution']['auth_method'], 'claude.ai')
            self.assertEqual(result['native_execution']['permission'], 'full_access')
            self.assertEqual({key: os.environ[key] for key in expected}, inherited)
            self.assertTrue(set(expected).isdisjoint(native.adapters._environment()))
            with self.make_stub(codex_events(), before=
                    "assert 'BASH_DEFAULT_TIMEOUT_MS' not in os.environ; "
                    "assert 'BASH_MAX_TIMEOUT_MS' not in os.environ; assert '--settings' not in sys.argv"):
                codex = await native.invoke_native('codex', 'hello', self.root)
            self.assertEqual(codex['status'], 'completed')

    async def test_claude_vendor_timer_override_does_not_override_host_deadline_cleanup(self):
        events = [{'type': 'system', 'subtype': 'init', 'session_id': SESSION},
                  {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'long-bash',
                    'name': 'Bash', 'input': {'command': 'synthetic long command'}}]}}]
        before = "assert os.environ['BASH_MAX_TIMEOUT_MS'] == '2147483647'"
        with self.make_stub(events, agent='claude', before=before, after='time.sleep(60)'):
            result = await native.invoke_native('claude', 'hello', self.root, timeout=0.5,
                permission='full_access')
        self.assertEqual(result['status'], 'timeout')
        self.assertEqual(result['failure_code'], 'deadline_exceeded')
        self.assertTrue(result['cleanup_confirmed'])
        self.assertEqual(result['native_execution']['tool_calls'], 1)
        self.assertTrue(result['native_execution']['side_effects_possible'])

    async def test_unconfirmed_auth_never_infers(self):
        marker = self.root / 'inference'
        with self.make_stub(codex_events(), auth=False, before=f"open({str(marker)!r},'w').write('bad')"):
            with self.assertRaisesRegex(RuntimeError, 'inference refused'):
                await native.invoke_native('codex', 'hello', self.root)
        self.assertFalse(marker.exists())

    async def test_unknown_codex_item_counts_as_a_paired_tool_and_keeps_the_valid_final(self):
        # Catches three defects: an item kind a newer Codex added ending a call
        # that finished normally; that item being left out of the paired tool
        # counts or reported as effect-free; and its name or arguments leaving
        # the parser.
        events = codex_events()
        events.insert(2, {'type': 'item.started', 'item': {'id': 'x', 'type': 'future_tool',
            'arguments': 'DO_NOT_PUBLISH_ARGUMENT'}})
        events.insert(3, {'type': 'item.completed', 'item': {'id': 'x', 'type': 'future_tool',
            'result': 'DO_NOT_PUBLISH_RESULT', 'status': 'completed'}})
        observed = []
        with self.make_stub(events):
            result = await native.invoke_native('codex', 'hello', self.root, on_activity=observed.append,
                response_schema=SCHEMA, receipt_dir=self.root / 'private')
        self.assertEqual((result['status'], result.get('failure_code')), ('completed', None))
        self.assertEqual(json.loads(result['text']), {'message': 'done', 'action': 'finish'})
        evidence = result['native_execution']
        self.assertEqual((evidence['tool_calls'], evidence['tool_results']), (2, 2))
        self.assertTrue(evidence['side_effects_possible'])
        self.assertEqual([(event['kind'], event['state'], event['operation']) for event in observed],
                         [('unknown', 'started', 'use_tool'), ('unknown', 'completed', 'use_tool'),
                          ('command_execution', 'started', 'run_command'),
                          ('command_execution', 'completed', 'run_command')])
        receipt = Path(evidence['receipt_path']).read_text()
        for text in (json.dumps(result), json.dumps(observed), receipt):
            self.assertNotIn('DO_NOT_PUBLISH', text)
        self.assertNotIn('future_tool', json.dumps(result) + json.dumps(observed))
        self.assertEqual([json.loads(line)['data'] for line in receipt.splitlines()
                          if json.loads(line)['data']['type'] == 'native_protocol_diagnostic'],
                         [{'type': 'native_protocol_diagnostic', 'ignored': ['native_tool_unknown'],
                           'event_type': 'item.started', 'item_type': 'future_tool'},
                          {'type': 'native_protocol_diagnostic', 'ignored': ['native_tool_unknown'],
                           'event_type': 'item.completed', 'item_type': 'future_tool'}])

    async def test_unknown_top_level_event_is_skipped_and_noted(self):
        # Catches: an event type a newer CLI added ending the call, before or
        # after the turn's own terminal, or being taken as proof nothing ran.
        events = codex_events()
        events.insert(2, {'type': 'mystery', 'body': 'DO_NOT_STORE_BODY'})
        with self.make_stub(events + [{'type': 'mystery'}]):
            result = await native.invoke_native('codex', 'hello', self.root, response_schema=SCHEMA,
                receipt_dir=self.root / 'private')
        self.assertEqual((result['status'], result.get('failure_code')), ('completed', None))
        self.assertEqual(json.loads(result['text']), {'message': 'done', 'action': 'finish'})
        self.assertEqual((result['native_execution']['tool_calls'], result['native_execution']['tool_results']), (1, 1))
        self.assertTrue(result['native_execution']['side_effects_possible'])
        receipt = Path(result['native_execution']['receipt_path']).read_text()
        self.assertNotIn('DO_NOT_STORE', receipt)
        self.assertEqual([json.loads(line)['data'] for line in receipt.splitlines()].count(
            {'type': 'native_protocol_diagnostic', 'ignored': ['native_protocol_unknown'], 'event_type': 'mystery'}), 2)

    async def test_skipped_protocol_receipt_records_labels_without_private_values(self):
        # Catches: an unreadable event ending the call, or the note kept about
        # it holding anything but protocol labels.
        for event, diagnostic in [
            ({'type': 'future_metadata', 'subtype': 'future_startup_notice',
              'output': ['DO_NOT_STORE_AUTH'], 'prompt': 'DO_NOT_STORE_PROMPT',
              'thinking': 'DO_NOT_STORE_THINKING'},
             {'type': 'native_protocol_diagnostic', 'ignored': ['native_protocol_unknown'],
              'event_type': 'future_metadata', 'event_subtype': 'future_startup_notice'}),
            # A future system subtype is a labelled notice; an unsafe label is only skipped.
            ({'type': 'system', 'subtype': 'future subtype', 'content': 'DO_NOT_STORE_BODY'},
             {'type': 'native_protocol_diagnostic', 'ignored': ['native_protocol_unknown'], 'event_type': 'system'}),
        ]:
            events = [event, {'type': 'system', 'subtype': 'init', 'session_id': SESSION},
                      {'type': 'result', 'subtype': 'success', 'session_id': SESSION, 'result': 'done'}]
            with self.subTest(event_type=event['type']), self.make_stub(events, agent='claude'):
                result = await asyncio.wait_for(native.invoke_native('claude', 'hello', self.root,
                    receipt_dir=self.root / 'private'), 5)
            self.assertEqual((result['status'], result.get('failure_code'), result['text']), ('completed', None, 'done'))
            self.assertTrue(result['cleanup_confirmed'])
            text = Path(result['native_execution']['receipt_path']).read_text()
            self.assertNotIn('DO_NOT_STORE', text)
            self.assertEqual(json.loads(text.splitlines()[0])['data'], diagnostic)
        self.assertEqual(native._protocol_diagnostic(json.dumps({'type': {'auth': 'secret'},
            'subtype': 'DO NOT STORE CONTENT'}).encode()), {'type': 'native_protocol_diagnostic'})

    async def test_unreadable_claude_blocks_and_tool_names_are_skipped_and_named_tools_still_pair(self):
        # Catches four defects: a block kind or tool name the parser cannot
        # read ending the call; the unnamed tool's result breaking the pairing
        # of calls and results; an unnamed tool without a result failing the
        # call as a missing result; and any of their content being published.
        def events(*, unnamed_result):
            results = [{'type': 'tool_result', 'tool_use_id': 'named', 'content': 'DO_NOT_PUBLISH_OUTPUT'},
                       {'type': 'text', 'text': 'DO_NOT_PUBLISH_USER_TEXT'}]
            if unnamed_result:
                results.insert(0, {'type': 'tool_result', 'tool_use_id': 'unnamed', 'is_error': True,
                                   'content': 'DO_NOT_PUBLISH_UNNAMED_OUTPUT'})
            return [
                {'type': 'system', 'subtype': 'init', 'session_id': SESSION},
                {'type': 'assistant', 'message': {'content': [
                    {'type': 'thinking', 'thinking': 'DO_NOT_PUBLISH_THINKING'},
                    {'type': 'server_tool_use', 'id': 'server', 'name': 'web_search',
                     'input': {'query': 'DO_NOT_PUBLISH_QUERY'}},
                    {'type': 'tool_use', 'id': 'unnamed', 'name': 'DO_NOT_PUBLISH name with spaces',
                     'input': {'argument': 'DO_NOT_PUBLISH_ARGUMENT'}},
                    {'type': 'tool_use', 'id': 'named', 'name': 'Bash',
                     'input': {'command': 'echo DO_NOT_PUBLISH_COMMAND'}}]}},
                {'type': 'user', 'message': {'content': results}},
                {'type': 'result', 'subtype': 'success', 'session_id': SESSION, 'structured_output': FINAL}]
        for unnamed_result, counts, activity in [
                (True, (2, 2), [('unknown', 'started'), ('Bash', 'started'), ('unknown', 'failed'), ('Bash', 'completed')]),
                (False, (1, 1), [('unknown', 'started'), ('Bash', 'started'), ('Bash', 'completed')])]:
            observed = []
            with self.subTest(unnamed_result=unnamed_result), \
                    self.make_stub(events(unnamed_result=unnamed_result), agent='claude'):
                result = await native.invoke_native('claude', 'hello', self.root, permission='full_access',
                    response_schema=SCHEMA, on_activity=observed.append)
                self.assertEqual((result['status'], result.get('failure_code')), ('completed', None))
                self.assertEqual(json.loads(result['text']), {'message': 'done', 'action': 'finish'})
                evidence = result['native_execution']
                self.assertEqual((evidence['tool_calls'], evidence['tool_results']), counts)
                self.assertTrue(evidence['side_effects_possible'])
                self.assertEqual([(event['kind'], event['state']) for event in observed], activity)
                self.assertNotIn('DO_NOT_PUBLISH', json.dumps(result) + json.dumps(observed))

    async def test_nonzero_exit_fails_despite_final(self):
        with self.make_stub(codex_events(), after='sys.exit(7)'):
            result = await native.invoke_native('codex', 'hello', self.root)
        self.assertEqual(result['failure_code'], 'cli_nonzero_exit')
        self.assertEqual(result['native_execution']['exit_code'], 7)

    async def test_session_mismatch_fails_preserves_actual_identity(self):
        with self.make_stub(codex_events()):
            result = await native.invoke_native('codex', 'hello', self.root, str(uuid.uuid4()))
        self.assertEqual(result['failure_code'], 'native_session_identity_mismatch')
        self.assertEqual(result['session_id'], SESSION)

    async def test_malformed_structured_final_fails(self):
        events = codex_events()
        events[-2]['item']['text'] = 'not json'
        with self.make_stub(events):
            result = await native.invoke_native('codex', 'hello', self.root, response_schema=SCHEMA)
        self.assertEqual(result['failure_code'], 'protocol_turn_incomplete')

    async def test_timeout_cleans_group_child(self):
        marker = self.root / 'child'
        before = (f"child=subprocess.Popen([{sys.executable!r},'-c','import time; time.sleep(60)']); "
                  f"open({str(marker)!r},'w').write(str(child.pid))")
        with self.make_stub(codex_events()[:3], before=before, after='time.sleep(60)'):
            result = await native.invoke_native('codex', 'hello', self.root, timeout=0.5)
        self.assertEqual(result['status'], 'timeout')
        self.assertTrue(result['cleanup_confirmed'])
        table = native._processes()
        pid = int(marker.read_text())
        self.assertTrue(pid not in table or 'Z' in table[pid][3])
        self.assertTrue(result['native_execution']['side_effects_possible'])

    async def test_cancel_cleans_observed_detached_child(self):
        marker = self.root / 'child'
        before = (f"child=subprocess.Popen([{sys.executable!r},'-c','import time; time.sleep(60)'],start_new_session=True); "
                  f"open({str(marker)!r},'w').write(str(child.pid))")
        with self.make_stub(codex_events()[:3], before=before, after='time.sleep(60)'):
            task = asyncio.create_task(native.invoke_native('codex', 'hello', self.root))
            for _ in range(60):
                if marker.exists():
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(marker.exists())
            await asyncio.sleep(0.3)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError) as cancelled:
                await task
            self.assertTrue(cancelled.exception.native_execution['cleanup_confirmed'])
            self.assertTrue(cancelled.exception.native_execution['side_effects_possible'])
        table = native._processes()
        pid = int(marker.read_text())
        self.assertTrue(pid not in table or 'Z' in table[pid][3])

    async def test_cancel_during_auth_reports_never_started_only_after_status_process_cleanup(self):
        marker, inference = self.root / 'auth.pid', self.root / 'inference.started'
        self.stub.write_text(f'''#!{sys.executable}
import os, sys, time
from pathlib import Path
if 'status' in sys.argv:
    Path({str(marker)!r}).write_text(str(os.getpid()))
    time.sleep(60)
else:
    Path({str(inference)!r}).write_text('unexpected inference')
''')
        self.stub.chmod(0o700)
        with patch.object(native.adapters, 'find_codex', return_value=str(self.stub)):
            task = asyncio.create_task(native.invoke_native('codex', 'hello', self.root))
            for _ in range(100):
                if marker.exists():
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(marker.exists())
            task.cancel()
            with self.assertRaises(asyncio.CancelledError) as cancelled:
                await task
        evidence = cancelled.exception.native_execution
        self.assertTrue(evidence['never_started'])
        self.assertTrue(evidence['cleanup_confirmed'])
        self.assertFalse(evidence['side_effects_possible'])
        self.assertEqual((evidence['tool_calls'], evidence['tool_results']), (0, 0))
        self.assertIsNone(evidence['receipt_path'])
        self.assertFalse(inference.exists())
        with self.assertRaises(ProcessLookupError):
            os.kill(int(marker.read_text()), 0)

    async def test_auth_cleanup_failure_never_reports_its_live_status_process_clean(self):
        marker = self.root / 'auth.pid'
        self.stub.write_text(f'''#!{sys.executable}
import os, time
from pathlib import Path
Path({str(marker)!r}).write_text(str(os.getpid()))
time.sleep(60)
''')
        self.stub.chmod(0o700)
        processes = []
        terminate = native.adapters._terminate
        async def unconfirmed(process):
            processes.append(process)
            raise RuntimeError('Synthetic cleanup failure')
        try:
            with patch.object(native.adapters, 'find_codex', return_value=str(self.stub)), \
                    patch.object(native.adapters, '_terminate', side_effect=unconfirmed):
                task = asyncio.create_task(native.invoke_native('codex', 'hello', self.root))
                for _ in range(100):
                    if marker.exists():
                        break
                    await asyncio.sleep(0.01)
                self.assertTrue(marker.exists())
                task.cancel()
                with self.assertRaises(RuntimeError) as failed:
                    await task
            evidence = failed.exception.native_execution
            self.assertTrue(evidence['never_started'])
            self.assertFalse(evidence['cleanup_confirmed'])
            os.kill(int(marker.read_text()), 0)
        finally:
            for process in processes:
                await terminate(process)

    async def test_auth_rejection_keeps_no_session_proof_without_claiming_inference(self):
        with self.make_stub([], auth=False):
            with self.assertRaises(RuntimeError) as failed:
                await native.invoke_native('codex', 'hello', self.root)
        evidence = failed.exception.native_execution
        self.assertTrue(evidence['never_started'])
        self.assertTrue(evidence['cleanup_confirmed'])
        self.assertIsNone(evidence['receipt_path'])

    async def test_auth_deadline_preserves_cancelled_status_child_cleanup_proof(self):
        marker = self.root / 'auth.pid'
        self.stub.write_text(f'''#!{sys.executable}
import os, time
from pathlib import Path
Path({str(marker)!r}).write_text(str(os.getpid()))
time.sleep(60)
''')
        self.stub.chmod(0o700)
        processes = []
        terminate = native.adapters._terminate
        async def tracked(process):
            processes.append(process)
            await terminate(process)
        with patch.object(native.adapters, 'find_codex', return_value=str(self.stub)), \
                patch.object(native.adapters, '_terminate', side_effect=tracked):
            with self.assertRaises(asyncio.TimeoutError) as failed:
                await native.invoke_native('codex', 'hello', self.root, timeout=0.15)
        self.assertTrue(failed.exception.native_execution['never_started'])
        self.assertTrue(failed.exception.native_execution['cleanup_confirmed'])
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].returncode)
        with self.assertRaises(ProcessLookupError):
            os.killpg(processes[0].pid, 0)

    async def test_claude_quota_after_tool_preserves_side_effect_marker(self):
        events = [
            {'type': 'system', 'subtype': 'init', 'session_id': SESSION},
            {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'a',
                'name': 'Write', 'input': {'file_path': 'hidden'}}]}},
            {'type': 'assistant', 'isApiErrorMessage': True, 'error': 'rate_limit',
                'message': {'content': [{'type': 'text', 'text': "You've hit your weekly limit · resets 3pm (America/Vancouver)"}]}},
            {'type': 'result', 'subtype': 'error_during_execution', 'is_error': True,
                'session_id': SESSION},
        ]
        with self.make_stub(events, agent='claude', after='sys.exit(1)'):
            result = await native.invoke_native('claude', 'hello', self.root)
        self.assertEqual(result['failure_code'], 'subscription_limit_reached')
        self.assertTrue(result['native_execution']['side_effects_possible'])
        self.assertEqual(result['text'], '')

    async def test_structured_provider_limit_after_completed_tool_keeps_cleanup_receipt(self):
        events = [
            {'type': 'system', 'subtype': 'init', 'session_id': SESSION},
            {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'a',
                'name': 'Write', 'input': {'file_path': 'hidden'}}]}},
            {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'a',
                'content': 'actual tool result', 'is_error': False}]}},
            {'type': 'assistant', 'session_id': SESSION, 'isApiErrorMessage': True,
                'error': 'rate_limit', 'apiError': 'usage_limit_reached',
                'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'PRIVATE RESET TEXT'}]}},
            {'type': 'result', 'subtype': 'success', 'is_error': True, 'session_id': SESSION},
        ]
        with self.make_stub(events, agent='claude', after='sys.exit(1)'):
            result = await native.invoke_native('claude', 'hello', self.root,
                receipt_dir=self.root / 'private')
        self.assertEqual(result['failure_code'], 'subscription_limit_reached')
        evidence = result['native_execution']
        self.assertEqual((evidence['tool_calls'], evidence['tool_results']), (1, 1))
        self.assertTrue(evidence['side_effects_possible'])
        self.assertTrue(evidence['cleanup_confirmed'])
        self.assertEqual(evidence['exit_code'], 1)
        receipt = Path(evidence['receipt_path']).read_text()
        self.assertIn('usage_limit_reached', receipt)
        self.assertIn('actual tool result', receipt)
        self.assertNotIn('PRIVATE RESET TEXT', receipt)

    async def test_wrong_session_limit_does_not_retire_provider(self):
        events = [
            {'type': 'system', 'subtype': 'init', 'session_id': SESSION},
            {'type': 'assistant', 'session_id': str(uuid.uuid4()), 'isApiErrorMessage': True,
                'error': 'rate_limit', 'apiError': 'usage_limit_reached',
                'message': {'content': [{'type': 'text', 'text': 'quota'}]}},
            {'type': 'result', 'subtype': 'success', 'is_error': True, 'session_id': SESSION},
        ]
        with self.make_stub(events, agent='claude', after='sys.exit(1)'):
            result = await native.invoke_native('claude', 'hello', self.root)
        self.assertEqual(result['failure_code'], 'native_session_identity_mismatch')

    async def test_namespaced_claude_mcp_tool_preserves_paired_receipt(self):
        name = 'mcp__local_fixture__read_value'
        events = [
            {'type': 'system', 'subtype': 'init', 'session_id': SESSION},
            {'type': 'assistant', 'message': {'content': [
                {'type': 'tool_use', 'id': 'mcp-call', 'name': name, 'input': {'key': 'example'}}]}},
            {'type': 'user', 'message': {'content': [
                {'type': 'tool_result', 'tool_use_id': 'mcp-call', 'content': 'example-value'}]}},
            {'type': 'result', 'subtype': 'success', 'session_id': SESSION, 'structured_output': FINAL}]
        with self.make_stub(events, agent='claude'):
            result = await native.invoke_native('claude', 'fixture', self.root,
                permission='full_access', response_schema=SCHEMA, receipt_dir=self.root / 'private')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual((result['native_execution']['tool_calls'], result['native_execution']['tool_results']), (1, 1))
        self.assertIn(name, Path(result['native_execution']['receipt_path']).read_text())
        for invalid in ('', None, {}, 'mcp__server__bad name', 'Bad\x00Name', 'x' * 257):
            self.assertFalse(native._claude_tool_name_valid(invalid))

    async def test_new_native_claude_tool_name_is_not_an_application_allowlist(self):
        init = {'type': 'system', 'subtype': 'init', 'session_id': SESSION}
        call = {'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'id': 'new-tool', 'name': 'EndConversation', 'input': {}}]}}
        result = {'type': 'user', 'message': {'content': [
            {'type': 'tool_result', 'tool_use_id': 'new-tool', 'content': 'done'}]}}
        final = {'type': 'result', 'subtype': 'success', 'session_id': SESSION, 'structured_output': FINAL}
        with self.make_stub([init, call, result, final], agent='claude'):
            complete = await native.invoke_native('claude', 'fixture', self.root,
                permission='plan', response_schema=SCHEMA)
        self.assertEqual(complete['status'], 'completed')
        self.assertEqual((complete['native_execution']['tool_calls'], complete['native_execution']['tool_results']), (1, 1))
        with self.make_stub([init, call, final], agent='claude'):
            missing = await native.invoke_native('claude', 'fixture', self.root,
                permission='plan', response_schema=SCHEMA)
        self.assertEqual(missing['failure_code'], 'native_tool_result_missing')
        wrong = {'type': 'user', 'message': {'content': [
            {'type': 'tool_result', 'tool_use_id': 'unobserved', 'content': 'done'}]}}
        with self.make_stub([init, call, wrong, final], agent='claude'):
            mismatch = await native.invoke_native('claude', 'fixture', self.root,
                permission='plan', response_schema=SCHEMA)
        self.assertNotEqual(mismatch['status'], 'completed')

    async def test_claude_repeated_tool_identity_keeps_its_first_name_and_never_ends_the_call(self):
        # Catches two defects: a tool ID repeated under another name ending the
        # call, and the repeat renaming the tool, counting it twice or turning
        # a format call into an executed tool (or the reverse).
        for first, second, counts, started in (
                ('Read', 'Read', (1, 1), ['Read']),
                ('Read', 'EndConversation', (1, 1), ['Read']),
                ('Read', 'StructuredOutput', (1, 1), ['Read']),
                ('StructuredOutput', 'Read', (0, 0), [])):
            with self.subTest(first=first, second=second):
                events = [{'type': 'system', 'subtype': 'init', 'session_id': SESSION}]
                for name in (first, second):
                    events.append({'type': 'assistant', 'message': {'content': [
                        {'type': 'tool_use', 'id': 'same-id', 'name': name, 'input': {}}]}})
                events.extend([
                    {'type': 'user', 'message': {'content': [
                        {'type': 'tool_result', 'tool_use_id': 'same-id', 'content': 'done'}]}},
                    {'type': 'result', 'subtype': 'success', 'session_id': SESSION, 'structured_output': FINAL}])
                observed = []
                with self.make_stub(events, agent='claude'):
                    result = await native.invoke_native('claude', 'fixture', self.root,
                        permission='full_access', response_schema=SCHEMA, on_activity=observed.append)
                self.assertEqual((result['status'], result.get('failure_code')), ('completed', None))
                evidence = result['native_execution']
                self.assertEqual((evidence['tool_calls'], evidence['tool_results']), counts)
                self.assertEqual([event['kind'] for event in observed if event['state'] == 'started'], started)
                # A Read was announced in every case, whatever it was later called.
                self.assertTrue(evidence['side_effects_possible'])

    async def test_exact_legacy_config_warning_keeps_receipt_and_real_final(self):
        notice = ('Codex is ignoring 1 unrecognized configuration setting. '
                  'Check for typos or deprecated settings.\n'
                  '  user (/Users/example/.codex/config.toml): `features.rmcp_client` is ignored.')
        events = codex_events()
        events.insert(1, {'type': 'item.completed', 'item': {'type': 'error', 'message': notice}})
        with self.make_stub(events):
            result = await native.invoke_native('codex', 'fixture', self.root,
                permission='plan', response_schema=SCHEMA, receipt_dir=self.root / 'private')
        self.assertEqual(result['status'], 'completed')
        self.assertIn({'type': 'warning', 'code': 'ignored_legacy_config_notice'}, result['events'])
        receipt = Path(result['native_execution']['receipt_path']).read_text()
        self.assertIn('ignored_legacy_config_notice', receipt)
        self.assertNotIn('/Users/example', receipt)
        no_final = [event for event in events if event.get('item', {}).get('type') != 'agent_message']
        with self.make_stub(no_final):
            absent = await native.invoke_native('codex', 'fixture', self.root,
                permission='plan', response_schema=SCHEMA)
        self.assertEqual(absent['status'], 'failed')
        self.assertEqual(absent['failure_code'], 'protocol_turn_incomplete')

    async def test_unknown_tool_started_and_never_finished_neither_fails_nor_looks_effect_free(self):
        # Catches three defects: an unknown item that only ever starts ending
        # the call; it failing the finished call as a missing tool result or
        # leaving calls and results unequal; and the call then being reported
        # as effect-free, which would let it be replayed blindly.
        events = codex_events()
        events.insert(2, {'type': 'item.started', 'item': {'id': 'x', 'type': 'new_unknown_tool'}})
        with self.make_stub(events):
            result = await asyncio.wait_for(native.invoke_native('codex', 'hello', self.root,
                response_schema=SCHEMA), 5)
        self.assertEqual((result['status'], result.get('failure_code')), ('completed', None))
        self.assertEqual(json.loads(result['text']), {'message': 'done', 'action': 'finish'})
        evidence = result['native_execution']
        self.assertEqual((evidence['tool_calls'], evidence['tool_results']), (1, 1))
        self.assertTrue(evidence['side_effects_possible'])
        # With nothing else in the turn, the unknown item alone still marks it.
        alone = [codex_events()[0], events[2], *codex_events()[-2:]]
        with self.make_stub(alone):
            result = await asyncio.wait_for(native.invoke_native('codex', 'hello', self.root,
                response_schema=SCHEMA), 5)
        self.assertEqual((result['status'], result.get('failure_code')), ('completed', None))
        self.assertEqual((result['native_execution']['tool_calls'], result['native_execution']['tool_results']), (0, 0))
        self.assertTrue(result['native_execution']['side_effects_possible'])

    async def test_duplicate_terminal_is_not_success(self):
        with self.make_stub(codex_events() + [codex_events()[-1]]):
            result = await native.invoke_native('codex', 'hello', self.root)
        self.assertEqual(result['failure_code'], 'protocol_turn_incomplete')

    async def test_a_running_call_is_tracked_through_its_process_watch(self):
        # Catches: the tracker starting ps ten times a second again instead of
        # asking its watch (a quarter of a core for every call at work).
        looks = []
        table = native._ProcessWatch.table

        def counted(watch):
            looks.append(watch)
            return table(watch)

        # Two seconds: the CLI starts under its runner, which on a busy machine takes
        # part of a second before the tracker's first look.
        with self.make_stub(codex_events(), before='time.sleep(2)'), \
                patch.object(native._ProcessWatch, 'table', autospec=True, side_effect=counted):
            result = await native.invoke_native('codex', 'hello', self.root)
        self.assertEqual((result['status'], result['cleanup_confirmed']), ('completed', True))
        self.assertGreaterEqual(len(looks), 4)
        self.assertEqual(len(set(map(id, looks))), 1)  # One watch for the whole call: it remembers its last look with ps.

    async def test_cleanup_waits_for_a_slow_child_to_exit(self):
        # Catches a child that needs a moment to die after SIGKILL (an MCP server on a busy machine) being
        # reported as alive, which used to stop the whole room.
        process = await asyncio.create_subprocess_exec(sys.executable, '-c', 'pass', start_new_session=True)
        await process.wait()
        seen = []
        def table():
            seen.append(1)
            return {999_999: (1, 999_999, 'Mon Jan  1 00:00:00 2026', 'S')} if len(seen) <= 4 else {}
        with patch.object(native, '_processes', side_effect=table), patch.object(native, '_CLEANUP_SETTLE_SECONDS', 5):
            self.assertTrue(await native._cleanup(process, {999_999: 'Mon Jan  1 00:00:00 2026'}))
        with patch.object(native, '_processes', return_value={999_999: (1, 999_999, 'Mon Jan  1 00:00:00 2026', 'S')}), \
             patch.object(native, '_CLEANUP_SETTLE_SECONDS', 0.3):
            self.assertFalse(await native._cleanup(process, {999_999: 'Mon Jan  1 00:00:00 2026'}))

    def test_a_recorded_pid_given_to_another_program_does_not_make_its_children_ours(self):
        # Catches cleanup ending processes that have nothing to do with the call: over a long call the
        # system reuses the PID of a child that exited, and whatever that unrelated program starts was
        # recorded as ours (seen on a real machine: an installer's `sleep` was terminated).
        launch, gone, bystander_child, live_child, grandchild, ours_again = 100, 4242, 4243, 500, 501, 600
        owned = {launch: 'Mon Nov 16 14:29:00 2026', gone: 'Mon Nov 16 14:40:00 2026', live_child: 'Mon Nov 16 15:00:00 2026',
                 ours_again: 'Mon Nov 16 14:35:00 2026'}
        table = {launch: (1, launch, 'Mon Nov 16 14:29:00 2026', 'S'),
                 gone: (1, gone, 'Mon Nov 16 16:32:00 2026', 'S'),             # the same number, another program
                 bystander_child: (gone, gone, 'Mon Nov 16 16:32:05 2026', 'S'),
                 live_child: (launch, 777, 'Mon Nov 16 15:00:00 2026', 'S'),   # still the process we recorded
                 grandchild: (live_child, 777, 'Mon Nov 16 16:31:00 2026', 'S'),
                 ours_again: (launch, launch, 'Mon Nov 16 16:30:00 2026', 'S')}  # the number came back to the launch
        native._remember(launch, owned, table)
        self.assertNotIn(bystander_child, owned)
        self.assertEqual(owned[gone], 'Mon Nov 16 14:40:00 2026')
        self.assertEqual(owned[grandchild], 'Mon Nov 16 16:31:00 2026')
        # Without the new start time cleanup would skip it and leave it running.
        self.assertEqual(owned[ours_again], 'Mon Nov 16 16:30:00 2026')

    async def test_cleanup_leaves_the_children_of_a_reused_pid_running(self):
        # The same defect on real processes: a bystander whose parent's PID is in the record with
        # another start time must still be running after cleanup.
        bystander = await asyncio.create_subprocess_exec(
            sys.executable, '-c', 'import subprocess, sys; child = subprocess.Popen(["sleep", "30"]); print(child.pid, flush=True); child.wait()',
            stdout=asyncio.subprocess.PIPE, start_new_session=True)
        child = int((await bystander.stdout.readline()).decode())
        process = await asyncio.create_subprocess_exec(sys.executable, '-c', 'pass', start_new_session=True)
        await process.wait()
        try:
            self.assertTrue(await native._cleanup(process, {bystander.pid: 'Mon Jan  1 00:00:00 2024'}))
            await asyncio.sleep(0.3)
            os.kill(child, 0)  # raises ProcessLookupError when cleanup ended it
            self.assertIsNone(bystander.returncode)
        finally:
            for pid in (child, bystander.pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            await bystander.wait()

    async def test_cleanup_inspection_failure_is_not_confirmed(self):
        with self.make_stub(codex_events()):
            with patch.object(native, '_processes', side_effect=RuntimeError('inspection unavailable')):
                result = await native.invoke_native('codex', 'hello', self.root)
        self.assertFalse(result['cleanup_confirmed'])
        self.assertEqual(result['failure_code'], 'native_cleanup_unconfirmed')


    async def test_real_subprocess_public_speech_callback_precedes_final_return_for_both_providers(self):
        speech = 'I will handle the implementation; please check the edge cases.'
        for agent in ('codex', 'claude'):
            with self.subTest(agent=agent):
                if agent == 'codex':
                    events = codex_events()
                    events.insert(2, {'type': 'item.completed', 'item': {'id': 'public-speech',
                        'type': 'agent_message', 'text': speech}})
                else:
                    events = [
                        {'type': 'system', 'subtype': 'init', 'session_id': SESSION},
                        {'type': 'assistant', 'session_id': SESSION, 'uuid': str(uuid.uuid4()),
                         'parent_tool_use_id': None, 'message': {'role': 'assistant',
                         'content': [{'type': 'text', 'text': speech}]}},
                        {'type': 'result', 'subtype': 'success', 'session_id': SESSION,
                         'structured_output': FINAL},
                    ]
                observed = []
                def callback(event):
                    if event['type'] == 'native_progress':
                        self.assertFalse(operation.done())
                    observed.append(event)
                with self.make_stub(events, agent=agent):
                    operation = asyncio.create_task(native.invoke_native(agent, 'hello', self.root,
                        response_schema=SCHEMA, on_activity=callback))
                    result = await operation
                self.assertEqual(result['status'], 'completed')
                self.assertEqual(json.loads(result['text']), FINAL)
                self.assertEqual([event['text'] for event in observed if event['type'] == 'native_progress'], [speech])


class CommandTests(unittest.TestCase):
    def test_permissions_are_real_flags_and_full_not_default(self):
        with patch.object(native.adapters, 'find_codex', return_value='/codex'), patch.object(native.adapters, 'find_claude', return_value='/claude'):
            for permission, sandbox in [('read_only','read-only'),('workspace_write','workspace-write'),('full_access','danger-full-access')]:
                command = native.native_command('codex', permission=permission)
                self.assertEqual(command[command.index('-s') + 1], sandbox)
                self.assertNotIn('--ephemeral', command)
            self.assertIn('read-only', native.native_command('codex'))
            full = native.native_command('claude', permission='full_access')
            self.assertIn('bypassPermissions', full)
            self.assertNotIn('--restricted', full)
            self.assertNotIn('--tools', full)
            workspace = native.native_command('claude', permission='workspace_write')
            self.assertIn('--restricted', workspace)
            self.assertIn('acceptEdits', workspace)
            self.assertNotIn('Bash', workspace[workspace.index('--tools') + 1])

    def test_native_modes_preserve_user_rules_tools_and_integrations(self):
        with patch.object(native.adapters, 'find_codex', return_value='/codex'), patch.object(native.adapters, 'find_claude', return_value='/claude'):
            for mode in ('plan', 'full_access'):
                codex = native.native_command('codex', permission=mode)
                self.assertFalse(set(codex) & {'--ignore-user-config', '--ignore-rules', '--disable'})
                self.assertNotIn('mcp_servers={}', codex)
                self.assertIn('forced_login_method="chatgpt"', codex)
                self.assertIn('model_provider="openai"', codex)
                self.assertEqual(codex[codex.index('-s') + 1],
                                 'read-only' if mode == 'plan' else 'danger-full-access')
                claude = native.native_command('claude', permission=mode)
                self.assertFalse(set(claude) & {'--safe-mode', '--restricted', '--tools',
                    '--strict-mcp-config', '--mcp-config', '--disable-slash-commands', '--no-chrome'})
                self.assertEqual(claude[claude.index('--permission-mode') + 1],
                                 'plan' if mode == 'plan' else 'bypassPermissions')
                self.assertEqual(json.loads(claude[claude.index('--settings') + 1])['apiKeyHelper'], '')
                # Catches: a background command or monitor waking the model in a
                # later turn, ending one call with several result events.
                self.assertEqual(json.loads(claude[claude.index('--settings') + 1])['env']['CLAUDE_CODE_DISABLE_BACKGROUND_TASKS'], '1')
                self.assertIn('--disallowedTools=Monitor,CronCreate,CronDelete,CronList,ScheduleWakeup', claude)
            for mode in ('read_only', 'workspace_write'):
                codex = native.native_command('codex', permission=mode)
                self.assertIn('--ignore-rules', codex)
                self.assertIn('--ignore-user-config', codex)
                self.assertIn('mcp_servers={}', codex)
                claude = native.native_command('claude', permission=mode)
                self.assertIn('--restricted', claude)
                self.assertIn('--safe-mode', claude)
                self.assertNotIn('Bash', claude[claude.index('--tools') + 1])

    def test_model_effort_and_explicit_session(self):
        with patch.object(native.adapters, 'find_codex', return_value='/codex'):
            command = native.native_command('codex', SESSION, runtime_settings={'model':'test-model','effort':'high'})
            self.assertIn('resume', command)
            self.assertIn(SESSION, command)
            self.assertIn('test-model', command)
            self.assertIn('model_reasoning_effort="high"', command)
            for value in ('last', '', '--last'):
                with self.assertRaises(ValueError):
                    native.native_command('codex', value)

    def test_codex_is_handed_its_inbox_by_a_hook_trusted_for_that_call_only(self):
        # Catches Codex left to read its inbox only when the prompt reminds it (a partner in a long
        # call read it once and then not again), the hook missing from the legacy modes, a trust that
        # names another key (Codex then lists the hook as untrusted and never runs it), and the trust
        # widened to every hook the user has never trusted.
        import shlex
        import tomllib
        with patch.object(native.adapters, 'find_codex', return_value='/codex'):
            for permission in ('plan', 'read_only', 'workspace_write', 'full_access'):
                for session in (None, SESSION):
                    with self.subTest(permission=permission, resumed=session is not None):
                        command = native.native_command('codex', session, permission=permission)
                        values = {}
                        for index, word in enumerate(command):
                            if word == '-c' and command[index + 1].startswith('hooks.'):
                                key, _, value = command[index + 1].partition('=')
                                values[key] = tomllib.loads('value = ' + value)['value']
                                if session:
                                    self.assertLess(index, command.index('resume'), 'a flag after resume is not read')
                        self.assertEqual(sorted(values), ['hooks.PostToolUse', 'hooks.state'])
                        (group,) = values['hooks.PostToolUse']
                        (hook,) = group['hooks']
                        self.assertEqual(sorted(group), ['hooks', 'matcher'])
                        self.assertEqual(sorted(hook), ['command', 'timeout', 'type'])
                        self.assertEqual((group['matcher'], hook['type'], hook['timeout']), ('*', 'command', 5))
                        executable, isolated, script = shlex.split(hook['command'])
                        self.assertEqual((executable, isolated, Path(script).name), (sys.executable, '-I', 'inbox_hook.py'))
                        self.assertTrue(Path(script).is_file())
                        self.assertEqual(values['hooks.state'], {'/<session-flags>/config.toml:post_tool_use:0:0':
                                                                 {'trusted_hash': native._codex_hook_trust(hook['command'], 5)}})
                        self.assertNotIn('--dangerously-bypass-hook-trust', command)
                        self.assertNotIn('hooks', [command[index + 1] for index, word in enumerate(command) if word == '--disable'])
                        if permission in ('read_only', 'workspace_write'):
                            # The user's own hooks stay out: their config, and so their trust, is not read.
                            self.assertIn('--ignore-user-config', command)
                            self.assertEqual([command[index + 1] for index, word in enumerate(command) if word == '--disable'],
                                             ['plugins', 'apps', 'remote_plugin', 'multi_agent', 'multi_agent_v2'])

    def test_codex_trust_hash_is_the_one_codex_reports_for_the_same_hook(self):
        # Catches a hash computed differently from Codex's own (key order, spacing, escaping, the
        # async field): Codex would list the hook as untrusted and skip it after every tool call.
        # Both samples are what `codex app-server` (codex-cli 0.144.4) answered to hooks/list for a
        # -c hooks.PostToolUse=[{matcher="*",hooks=[{type="command",command=...,timeout=5}]}] hook.
        self.assertEqual(native._codex_hook_trust('/usr/bin/true', 5),
                         'sha256:69d37d6fe3e70857735b0f520ad9947b1d3b03bd127d949071345f13e571d6f5')
        tricky = '\'/tmp/豆窝 dir/py\' -I "a\\"b\\\\c"\ttab'
        self.assertEqual(native._codex_hook_trust(tricky, 5),
                         'sha256:1fbe2789077e46eb38f8bceb5df6d94fc9ce18a6cd6fb5ab79541717fe469373')
        import tomllib
        for text in (tricky, 'line\nbreak \x7f \x01 "q" \\ end', '/Users/豆窝/.venv/bin/python'):
            self.assertEqual(tomllib.loads('value = ' + native._toml_string(text))['value'], text)




class ActivitySummaryTests(unittest.IsolatedAsyncioTestCase):
    def test_summary_uses_only_finite_labels_and_never_argument_content(self):
        for tool, expected in (("Read", "read_file"), ("Write", "write_file"),
                               ("Edit", "edit_file"), ("Grep", "search_files"),
                               ("WebFetch", "fetch_web"), ("Task", "delegate"),
                               ("image_generation", "generate_image"), ("mcp_tool_call", "use_tool")):
            with self.subTest(tool=tool):
                value = native._activity_summary(tool, {
                    "file_path": "/Users/PRIVATE_PERSON/secret-token.txt",
                    "url": "https://private.example/?key=PRIVATE_KEY",
                    "description": "All tests passed", "operation": "tests_passed",
                })
                self.assertEqual(value, {"operation": expected})

    def test_only_known_simple_leading_executables_are_labelled(self):
        cases = {
            "rg PRIVATE_KEY /Users/private": "rg",
            "git status --short": "git",
            "/private/hidden/.venv/bin/python3 script.py --token PRIVATE_KEY": "python3",
            "/bin/zsh -lc 'godot --headless --path /private/game'": "godot",
            "python -m unittest tests.private_suite": "python",
            "pytest -q": "pytest",
            "env TOKEN=PRIVATE_KEY python3 script.py": None,
            "rg secret . && git status": None,
            "python3 $(cat /private/token)": None,
            "python3 `cat /private/token`": None,
            "echo PRIVATE_KEY": None,
            "unknown /private/python3": None,
            "python3\ngit status": None,
            "'unterminated": None,
        }
        for command, executable in cases.items():
            with self.subTest(command=command):
                expected = {"operation": "run_command"}
                if executable:
                    expected["executable"] = executable
                self.assertEqual(native._activity_summary("Bash", {"command": command}), expected)
        self.assertEqual(native._activity_summary("Bash", {"command": ["python3"]}),
                         {"operation": "run_command"})
        self.assertEqual(native._activity_summary("Bash", {"command": "python3 " + "x" * 8192}),
                         {"operation": "run_command"})

    async def test_codex_summary_stays_bound_to_started_tool_without_output_claims(self):
        observed = []
        stream = native._Stream('codex', True, observed.append)
        events = [
            {'type': 'item.started', 'item': {'id': 'cmd', 'type': 'command_execution',
                'command': 'python3 /private/secret.py --key PRIVATE_KEY'}},
            {'type': 'item.completed', 'item': {'id': 'cmd', 'type': 'command_execution',
                'command': 'git status', 'aggregated_output': 'ALL TESTS PASSED PRIVATE_OUTPUT',
                'exit_code': 0, 'status': 'completed'}},
        ]
        for event in events:
            await stream.consume(json.dumps(event))
        self.assertIsNone(stream.failure)
        self.assertEqual([event['executable'] for event in observed], ['python3', 'python3'])
        self.assertEqual([event['operation'] for event in observed], ['run_command', 'run_command'])
        self.assertEqual(observed[-1]['exit_code'], 0)
        for private in ('PRIVATE_KEY', 'PRIVATE_OUTPUT', '/private', 'secret.py', 'PASSED'):
            self.assertNotIn(private, json.dumps(observed))

    async def test_claude_heartbeat_and_result_reuse_only_safe_started_summary(self):
        observed = []
        stream = native._Stream('claude', True, observed.append)
        events = [
            {'type': 'system', 'subtype': 'init', 'session_id': SESSION},
            {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'cmd',
                'name': 'Bash', 'input': {'command': '/bin/zsh -lc "godot --headless --path /private/game"'}}]}},
            {'type': 'tool_progress', 'tool_use_id': 'cmd-heartbeat-1', 'tool_name': 'Bash',
                'elapsed_time_seconds': 30, 'heartbeat': True, 'session_id': SESSION},
            {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'cmd',
                'content': 'PRIVATE_OUTPUT All tests passed', 'is_error': False}]}},
        ]
        for event in events:
            await stream.consume(json.dumps(event))
        self.assertIsNone(stream.failure)
        self.assertEqual([event['state'] for event in observed], ['started', 'running', 'completed'])
        self.assertTrue(all(event['operation'] == 'run_command' and event['executable'] == 'godot'
                            for event in observed))
        self.assertNotIn('/private', json.dumps(observed))
        self.assertNotIn('passed', json.dumps(observed))
        self.assertNotIn('PRIVATE_OUTPUT', json.dumps(observed))


class PublicProgressTests(unittest.IsolatedAsyncioTestCase):
    async def consume(self, agent, events, *, expected_session=None):
        observed = []
        stream = native._Stream(agent, True, observed.append, expected_session=expected_session)
        for event in events:
            await stream.consume(json.dumps(event))
        return stream, observed

    def codex_message(self, identifier='speech', text='I will implement the parser; please check the fixture.'):
        return {'type': 'item.completed', 'item': {'id': identifier, 'type': 'agent_message',
                'phase': 'commentary', 'text': text}}

    def claude_message(self, text='I found the missing edge case; can you check the caller?', **fields):
        return {'type': 'assistant', 'uuid': str(uuid.uuid4()), 'session_id': SESSION,
                'parent_tool_use_id': None, 'message': {'role': 'assistant',
                'content': [{'type': 'text', 'text': text}]}, **fields}

    async def test_codex_complete_commentary_is_original_and_deduplicated_without_tool_counts(self):
        speech = self.codex_message()
        stream, observed = await self.consume('codex', [
            {'type': 'thread.started', 'thread_id': SESSION},
            {**speech, 'type': 'item.started'}, {**speech, 'type': 'item.updated'}, speech, speech,
            self.codex_message('final', json.dumps(FINAL)),
            {'type': 'item.completed', 'item': {'id': 'reason', 'type': 'reasoning', 'text': 'PRIVATE_REASONING'}},
        ], expected_session=SESSION)
        self.assertEqual(observed, [{'type': 'native_progress', 'item_id': 'speech',
            'session_id': SESSION, 'text': speech['item']['text']}])
        self.assertEqual((stream.calls, stream.results), (0, 0))
        self.assertIsNone(stream.failure)
        self.assertNotIn('PRIVATE_REASONING', json.dumps(observed))

    async def test_codex_exec_agent_message_without_phase_is_public_but_reasoning_is_not(self):
        speech = self.codex_message()
        del speech['item']['phase']
        final = self.codex_message('final', json.dumps(FINAL))
        del final['item']['phase']
        _, observed = await self.consume('codex', [
            {'type': 'thread.started', 'thread_id': SESSION}, speech,
            {'type': 'item.completed', 'item': {'id': 'reason', 'type': 'reasoning', 'text': 'PRIVATE_REASONING'}},
            final,
        ])
        self.assertEqual([event['text'] for event in observed], [speech['item']['text']])

    async def test_codex_ambiguous_wrong_session_parent_or_noncommentary_never_publishes(self):
        base = self.codex_message()
        candidates = [base, {**base, 'item': {**base['item'], 'phase': 'final_answer'}},
                      {**base, 'item': {**base['item'], 'phase': 'analysis'}},
                      {**base, 'parent_thread_id': 'private-subagent'},
                      {**base, 'thread_id': str(uuid.uuid4())}]
        for candidate in candidates:
            _, observed = await self.consume('codex', [candidate])
            self.assertEqual(observed, [])
        for candidate in candidates[1:]:
            _, observed = await self.consume('codex', [{'type': 'thread.started', 'thread_id': SESSION}, candidate])
            self.assertEqual(observed, [])
        _, observed = await self.consume('codex', [{'type': 'thread.started', 'thread_id': SESSION}, base],
                                         expected_session=str(uuid.uuid4()))
        self.assertEqual(observed, [])

    async def test_claude_only_main_public_text_uuid_blocks_publish_once(self):
        speech = self.claude_message()
        speech['message']['content'] += [{'type': 'thinking', 'thinking': 'PRIVATE_THINKING'},
                                       {'type': 'redacted_thinking', 'data': 'PRIVATE_REDACTED'}]
        stream, observed = await self.consume('claude', [
            {'type': 'system', 'subtype': 'init', 'session_id': SESSION}, speech, speech])
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0]['text'], speech['message']['content'][0]['text'])
        self.assertEqual(observed[0]['item_id'], speech['uuid'] + ':0')
        self.assertIsNone(stream.failure)
        self.assertEqual((stream.calls, stream.results), (0, 0))
        self.assertNotIn('PRIVATE', json.dumps(observed))

    async def test_claude_unconfirmed_sidechain_replay_error_and_json_are_not_public(self):
        base = self.claude_message()
        candidates = [
            {key: value for key, value in base.items() if key != 'parent_tool_use_id'},
            {**base, 'parent_tool_use_id': 'private-task'},
            {**base, 'session_id': str(uuid.uuid4())},
            {**base, 'uuid': 'unconfirmed'}, {**base, 'isReplay': True},
            {**base, 'isSidechain': True}, {**base, 'isSynthetic': True},
            {**base, 'isApiErrorMessage': True},
            self.claude_message(json.dumps(FINAL)),
            self.claude_message('```json\n' + json.dumps(FINAL) + '\n```'),
        ]
        for candidate in candidates:
            with self.subTest(fields=tuple(candidate)):
                _, observed = await self.consume('claude', [
                    {'type': 'system', 'subtype': 'init', 'session_id': SESSION}, candidate])
                self.assertEqual(observed, [])

    async def test_display_cache_never_limits_messages_and_long_text_is_explicitly_truncated(self):
        messages = [self.codex_message(str(index)) for index in range(native._PUBLIC_PROGRESS_CACHE_SIZE + 1)]
        long_text = '公开发言' * native._MAX_PUBLIC_PROGRESS_BYTES
        stream, observed = await self.consume('codex', [{'type': 'thread.started', 'thread_id': SESSION},
            self.codex_message('too-long', long_text),
            self.codex_message('../private-path', 'private identifier'), *messages])
        self.assertEqual(len(observed), len(messages) + 1)
        self.assertEqual(len(stream.public_progress_ids), native._PUBLIC_PROGRESS_CACHE_SIZE)
        self.assertTrue(observed[0]['truncated'])
        self.assertEqual(observed[0]['original_characters'], len(long_text))
        self.assertTrue(long_text.startswith(observed[0]['text']))
        self.assertLessEqual(len(observed[0]['text'].encode('utf-8')), native._MAX_PUBLIC_PROGRESS_BYTES)
        self.assertNotIn('truncated', observed[-1])
        self.assertIsNone(stream.failure)
        self.assertEqual((stream.calls, stream.results), (0, 0))

    async def test_public_json_arrays_and_code_examples_are_preserved_as_data(self):
        examples = ['{"example": "keep this"}', '[1, 2, 3]',
                    '```json\n{"commands": ["an example"]}\n```',
                    '```python\nprint("hello")\n```', '{unfinished public snippet',
                    '{"message":"an example", "state":{}, "commands":[]}']
        stream, observed = await self.consume('codex', [{'type': 'thread.started', 'thread_id': SESSION},
            *[self.codex_message(str(index), text) for index, text in enumerate(examples)]])
        self.assertEqual([event['text'] for event in observed], examples)
        self.assertIsNone(stream.failure)
        envelope = {'message': 'done', 'state': 'done', 'commands': [], 'base_revision': 1,
                    'files': [], 'edits': [], 'unchanged_paths': [], 'resolved_conflicts': []}
        for candidate in (json.dumps(envelope), '```json\n' + json.dumps(envelope) + '\n```'):
            self.assertTrue(native._structured_final_text(candidate))

    async def test_public_commentary_does_not_replace_canonical_final_or_a_missing_terminal(self):
        # Catches: commentary standing in for the final answer; an unknown
        # event discarding a finished turn; a second terminal still passing.
        events = codex_events()
        events.insert(2, self.codex_message())
        stream, observed = await self.consume('codex', events, expected_session=SESSION)
        result = stream.result(0, SESSION)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(json.loads(result['text']), FINAL)
        self.assertEqual(len([event for event in observed if event['type'] == 'native_progress']), 1)
        self.assertEqual((stream.calls, stream.results), (1, 1))
        await stream.consume(json.dumps({'type': 'unknown_protocol'}))
        kept = stream.result(0, SESSION)
        self.assertEqual((kept['status'], kept.get('failure_code')), ('completed', None))
        self.assertEqual(json.loads(kept['text']), {'message': 'done', 'action': 'finish'})
        await stream.consume(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 1, 'output_tokens': 1}}))
        failed = stream.result(0, SESSION)
        self.assertEqual((failed['status'], failed['failure_code'], failed['text']), ('failed', 'protocol_turn_incomplete', ''))
