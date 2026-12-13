"""A native call outlives the host that launched it: real runner, real CLI stand-in processes.

The CLI here is a script that speaks Claude Code's stream-json for a while and
then finishes. Nothing calls a model.
"""
import asyncio
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from local_agent_coordinator import native_adapters as native

SESSION = '42619ac2-4bfa-446c-a773-5193109566ae'
FINAL = {'message': 'done', 'action': 'finish'}
SCHEMA = {'type': 'object', 'properties': {'message': {'type': 'string'}, 'action': {'type': 'string'}},
          'required': ['message', 'action'], 'additionalProperties': False}
SRC = str(Path(__file__).resolve().parents[1] / 'src')


def tool_pair(index):
    identifier = f'tool-{index}'
    return [{'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': identifier, 'name': 'Bash',
                                                           'input': {'command': f'step {index}'}}]}},
            {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': identifier,
                                                      'content': f'output {index}', 'is_error': False}]}}]


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    table = native._processes()
    return pid not in table or 'Z' in table[pid][3]


async def until(condition, seconds=15, message='condition never held'):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(message)
        await asyncio.sleep(0.02)


class NativeCallSurvivalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.stub = self.root / 'claude'
        self.gate = self.root / 'go'
        self.starts = self.root / 'starts'
        self.prompts = self.root / 'prompts'
        self.receipts = self.root / 'receipts'
        self.cleanup_pids = []

    def tearDown(self):
        # Whatever a test left running (a detached call nobody resumed).
        for directory in (self.root / 'calls').glob('*'):
            for _ in range(100):
                if not native.end_native_call(directory):
                    break
                time.sleep(0.05)
        for pid in self.cleanup_pids:
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
        self.tmp.cleanup()

    def make_stub(self, *, before=6, after=4, exit_code=0, extra=''):
        """A CLI that reports `before` tools, waits for the gate, reports `after` more and finishes."""
        events_before = [{'type': 'system', 'subtype': 'init', 'session_id': SESSION}]
        for index in range(before):
            events_before += tool_pair(index)
        events_after = [event for index in range(before, before + after) for event in tool_pair(index)]
        events_after.append({'type': 'result', 'subtype': 'success', 'session_id': SESSION,
                             'structured_output': FINAL, 'usage': {'input_tokens': 3, 'output_tokens': 2}})
        self.stub.write_text(f'''#!{sys.executable}
import json, os, subprocess, sys, time
if 'status' in sys.argv:
    print(json.dumps({{'loggedIn': True, 'authMethod': 'claude.ai', 'apiProvider': 'firstParty', 'subscriptionType': 'max'}}))
    sys.exit(0)
with open({str(self.starts)!r}, 'a') as file:
    file.write(str(os.getpid()) + '\\n')
with open({str(self.prompts)!r}, 'a') as file:
    file.write(sys.stdin.read() + '\\n')
{extra}
for event in {events_before!r}:
    print(json.dumps(event), flush=True)
    time.sleep(0.05)
while not os.path.exists({str(self.gate)!r}):
    time.sleep(0.02)
for event in {events_after!r}:
    print(json.dumps(event), flush=True)
    time.sleep(0.02)
sys.exit({exit_code})
''')
        self.stub.chmod(0o700)
        return patch.object(native.adapters, 'find_claude', return_value=str(self.stub))

    def new_call(self):
        directory = self.root / 'calls' / str(len(list((self.root / 'calls').glob('*'))) if (self.root / 'calls').exists() else 0)
        directory.mkdir(parents=True, mode=0o700)
        return native.NativeCall(directory)

    def started_pids(self):
        return [int(line) for line in self.starts.read_text().split()] if self.starts.exists() else []

    def start(self, call, observed, **options):
        return asyncio.create_task(native.invoke_native(
            'claude', 'the prompt', self.root, permission='full_access', response_schema=SCHEMA,
            on_activity=observed.append, receipt_dir=self.receipts, durable=call, **options))

    async def detach(self, task, call):
        call.detach()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError) as stopped:
            await task
        self.assertTrue(getattr(stopped.exception, 'native_detached', False))
        self.assertFalse(call.following)

    async def uninterrupted(self):
        """What the same call reports when its host never stops."""
        observed = []
        self.gate.touch()
        result = await native.invoke_native('claude', 'the prompt', self.root, permission='full_access',
                                            response_schema=SCHEMA, on_activity=observed.append,
                                            receipt_dir=self.receipts)
        for path in (self.gate, self.starts, self.prompts):
            path.unlink()
        return result, observed

    async def test_a_detached_call_keeps_running_and_the_next_host_reads_all_of_it(self):
        # Catches: a host that stops (upgrade, quit) killing the call, or a new host that
        # loses, repeats or re-announces what the call did before the restart.
        with self.make_stub():
            expected, expected_activity = await self.uninterrupted()
            call, activity = self.new_call(), []
            task = self.start(call, activity)
            await until(lambda: len(activity) >= 4, message='the call never reported its tools')
            await self.detach(task, call)
            [pid] = self.started_pids()
            await asyncio.sleep(0.5)
            self.assertFalse(gone(pid), 'the CLI was ended when its host stopped')
            self.gate.touch()
            result = await native.resume_native(native.NativeCall(call.directory), on_activity=activity.append)
        self.assertEqual(result['status'], 'completed', result.get('failure_code'))
        self.assertEqual(json.loads(result['text']), FINAL)
        self.assertEqual(result['usage'], expected['usage'])
        self.assertEqual(activity, expected_activity)
        self.assertEqual(result['native_execution']['tool_calls'], 10)
        self.assertTrue(result['cleanup_confirmed'])
        self.assertEqual(self.started_pids(), [pid], 'the CLI was started again')
        self.assertTrue(gone(pid))

    async def test_a_follow_that_is_detached_again_and_resumed_twice_sees_everything_once(self):
        # Catches: the second restart in one call repeating or dropping what the first new host read.
        with self.make_stub():
            expected, expected_activity = await self.uninterrupted()
            call, activity = self.new_call(), []
            task = self.start(call, activity)
            await until(lambda: len(activity) >= 4, message='the call never reported its tools')
            await self.detach(task, call)
            [pid] = self.started_pids()
            again = native.NativeCall(call.directory)
            follow = asyncio.create_task(native.resume_native(again, on_activity=activity.append))
            await until(lambda: again.following)
            await asyncio.sleep(0.3)
            await self.detach(follow, again)
            self.assertFalse(gone(pid))
            self.gate.touch()
            result = await native.resume_native(native.NativeCall(call.directory), on_activity=activity.append)
        self.assertEqual(result['status'], 'completed', result.get('failure_code'))
        self.assertEqual(json.loads(result['text']), FINAL)
        self.assertEqual(activity, expected_activity)
        self.assertEqual(result['events'], expected['events'])
        evidence = result['native_execution']
        self.assertEqual((evidence['tool_calls'], evidence['tool_results']), (10, 10))
        self.assertTrue(evidence['cleanup_confirmed'])
        self.assertEqual(evidence['exit_code'], 0)
        # The receipt holds the whole call once, as the uninterrupted call's does.
        rows = Path(evidence['receipt_path']).read_text().splitlines()
        uninterrupted = Path(expected['native_execution']['receipt_path']).read_text().splitlines()
        self.assertEqual(rows, uninterrupted)
        self.assertEqual(self.started_pids(), [pid], 'the CLI was started again')
        self.assertTrue(gone(pid))
        self.assertEqual(self.prompts.read_text(), 'the prompt\n')

    async def test_a_call_that_ends_while_no_host_follows_is_read_to_its_end(self):
        # Catches: a call that finished during the restart being lost, or its exit status guessed.
        for exit_code, outcome in ((0, ('completed', None)), (7, ('failed', 'cli_nonzero_exit'))):
            with self.subTest(exit_code=exit_code), self.make_stub(exit_code=exit_code):
                for path in (self.gate, self.starts):
                    path.unlink(missing_ok=True)
                call, activity = self.new_call(), []
                task = self.start(call, activity)
                await until(lambda: len(activity) >= 2)
                await self.detach(task, call)
                [pid] = self.started_pids()
                self.gate.touch()
                await until(lambda: (call.directory / 'exit.json').exists(), message='the runner never wrote the exit')
                self.assertTrue(gone(pid))
                self.assertEqual(native.inspect_native_call(call.directory), 'finished')
                result = await native.resume_native(native.NativeCall(call.directory), on_activity=activity.append)
                self.assertEqual((result['status'], result.get('failure_code')), outcome)
                self.assertEqual(result['native_execution']['exit_code'], exit_code)
                self.assertEqual(result['native_execution']['tool_calls'], 10)
                self.assertEqual(len([event for event in activity if event['state'] == 'started']), 10)
                self.assertTrue(result['cleanup_confirmed'])

    async def test_a_call_whose_processes_are_gone_is_not_followed(self):
        # Catches: a reboot or a killed runner read as a finished call, or as a success.
        with self.make_stub():
            call, activity = self.new_call(), []
            task = self.start(call, activity)
            await until(lambda: len(activity) >= 2)
            await self.detach(task, call)
            launch = json.loads((call.directory / 'launch.json').read_text())
            os.kill(launch['runner']['pid'], signal.SIGKILL)
            os.killpg(launch['cli']['pid'], signal.SIGKILL)
            await until(lambda: gone(launch['runner']['pid']) and gone(launch['cli']['pid']))
            self.assertEqual(native.native_call_problem(call.directory), 'process_gone')
            self.assertIsNone(native.inspect_native_call(call.directory))
            with self.assertRaises(native.NativeCallLost) as lost:
                await native.resume_native(native.NativeCall(call.directory))
            self.assertEqual(lost.exception.reason, 'process_gone')
            self.assertFalse(native.end_native_call(call.directory))

    async def test_a_recorded_pid_now_given_to_another_program_is_neither_followed_nor_ended(self):
        # Catches: following, or killing, an unrelated program that got the recorded PID.
        bystander = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True)
        self.cleanup_pids.append(bystander.pid)
        with self.make_stub():
            call, activity = self.new_call(), []
            task = self.start(call, activity)
            await until(lambda: len(activity) >= 2)
            await self.detach(task, call)
            launch = json.loads((call.directory / 'launch.json').read_text())
            real_runner, real_cli = launch['runner']['pid'], launch['cli']['pid']
            self.cleanup_pids += [real_cli]
            os.kill(real_runner, signal.SIGKILL)
            os.killpg(real_cli, signal.SIGKILL)
            await until(lambda: gone(real_runner) and gone(real_cli))
            for name in ('launch.json', 'started.json'):
                record = json.loads((call.directory / name).read_text())
                record['runner'] = {'pid': bystander.pid, 'started': 'Mon Jan 5 03:04:05 2026'}
                record['cli'] = {'pid': bystander.pid, 'started': 'Mon Jan 5 03:04:05 2026'}
                (call.directory / name).write_text(json.dumps(record))
            self.assertEqual(native.native_call_problem(call.directory), 'process_gone')
            self.assertFalse(native.end_native_call(call.directory))
        self.assertIsNone(bystander.poll())
        bystander.kill()
        bystander.wait()

    async def test_records_this_host_cannot_trust_are_not_followed(self):
        # Catches: a newer or older host's record, or a cut output, being followed as if understood.
        with self.make_stub():
            call, activity = self.new_call(), []
            task = self.start(call, activity)
            await until(lambda: len(activity) >= 4)
            await self.detach(task, call)
            directory = call.directory
            launch = (directory / 'launch.json').read_text()
            self.assertEqual(native.inspect_native_call(directory), 'running')
            (directory / 'launch.json').write_text(launch.replace('"version": 1', '"version": 2'))
            self.assertEqual(native.native_call_problem(directory), 'record_unreadable')
            (directory / 'launch.json').write_text(launch)
            delivered = json.loads((directory / 'read.json').read_text())['delivered']
            self.assertGreater(delivered, 0)
            (directory / 'read.json').write_text(json.dumps({'version': 1, 'delivered': (directory / 'output').stat().st_size + 10 ** 9}))
            self.assertEqual(native.native_call_problem(directory), 'output_truncated')
            (directory / 'read.json').write_text(json.dumps({'version': 1, 'delivered': delivered}))
            (directory / 'output').rename(directory / 'moved')
            self.assertEqual(native.native_call_problem(directory), 'output_missing')
            (directory / 'moved').rename(directory / 'output')
            self.assertIsNone(native.native_call_problem(directory))
            # What it left running is ended by the next host instead.
            while native.end_native_call(directory):
                await asyncio.sleep(0.1)
            self.assertTrue(all(gone(pid) for pid in self.started_pids()))

    async def test_an_unclaimed_call_and_what_it_started_are_ended_by_its_runner(self):
        # Catches: a call nobody comes back for running for ever, with what it started meanwhile.
        marker = self.root / 'grandchild'
        extra = (f"child = subprocess.Popen([{sys.executable!r}, '-c', 'import time; time.sleep(60)'], start_new_session=True)\n"
                 f"open({str(marker)!r}, 'w').write(str(child.pid))")
        # The detached child is started only after the host has gone, so only the runner can have seen it.
        stub = self.make_stub(extra=f"while not os.path.exists({str(self.root / 'away')!r}):\n    time.sleep(0.02)\n{extra}")
        with stub, patch.object(native, 'UNCLAIMED_CALL_SECONDS', 6):
            call, activity = self.new_call(), []
            task = self.start(call, activity)
            await until(lambda: self.started_pids())
            await asyncio.sleep(0.5)
            await self.detach(task, call)
            (self.root / 'away').touch()
            await until(lambda: marker.exists())
            grandchild = int(marker.read_text())
            self.cleanup_pids.append(grandchild)
            await until(lambda: (call.directory / 'exit.json').exists(), seconds=30, message='the runner never ended the call')
            ended = json.loads((call.directory / 'exit.json').read_text())
            self.assertEqual(ended['ended'], 'unclaimed')
            await until(lambda: gone(grandchild) and all(gone(pid) for pid in self.started_pids()))
            self.assertEqual(native.native_call_problem(call.directory), 'ended_unclaimed')

    async def test_a_call_whose_records_are_deleted_is_ended_by_its_runner(self):
        # Catches: a call nobody can ever follow again (its directory removed with the
        # app's data) running on, or its runner dying and leaving the CLI on its own.
        with self.make_stub():
            call, activity = self.new_call(), []
            task = self.start(call, activity)
            await until(lambda: len(activity) >= 2)
            await self.detach(task, call)
            launch = json.loads((call.directory / 'launch.json').read_text())
            shutil.rmtree(call.directory)
            await until(lambda: gone(launch['cli']['pid']) and gone(launch['runner']['pid']), seconds=20,
                        message='the call ran on after its records were deleted')

    async def test_a_call_past_its_deadline_while_unfollowed_ends_as_a_timeout(self):
        # Catches: the call's own deadline lapsing because the host that enforced it was gone.
        with self.make_stub():
            call, activity = self.new_call(), []
            task = self.start(call, activity, timeout=2.5)
            await until(lambda: len(activity) >= 2)
            await self.detach(task, call)
            await until(lambda: (call.directory / 'exit.json').exists(), seconds=20)
            self.assertEqual(json.loads((call.directory / 'exit.json').read_text())['ended'], 'deadline')
            self.assertEqual(native.inspect_native_call(call.directory), 'finished')
            result = await native.resume_native(native.NativeCall(call.directory))
        self.assertEqual((result['status'], result['failure_code']), ('timeout', 'deadline_exceeded'))
        self.assertTrue(result['native_execution']['side_effects_possible'])
        self.assertTrue(result['cleanup_confirmed'])

    async def test_the_users_stop_still_ends_a_call_that_could_outlive_its_host(self):
        # Catches: a durable call surviving a cancel that was not a host shutdown.
        with self.make_stub():
            for resumed in (False, True):
                with self.subTest(resumed=resumed):
                    self.starts.unlink(missing_ok=True)
                    call, activity = self.new_call(), []
                    task = self.start(call, activity)
                    await until(lambda: len(activity) >= 2)
                    if resumed:
                        await self.detach(task, call)
                        call = native.NativeCall(call.directory)
                        task = asyncio.create_task(native.resume_native(call))
                        await until(lambda: call.following)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError) as stopped:
                        await task
                    self.assertFalse(getattr(stopped.exception, 'native_detached', False))
                    self.assertTrue(stopped.exception.native_execution['cleanup_confirmed'])
                    launch = json.loads((call.directory / 'launch.json').read_text())
                    self.assertTrue(gone(launch['cli']['pid']))
                    self.assertTrue(gone(launch['runner']['pid']))

    async def test_a_host_killed_mid_call_leaves_the_call_for_the_next_host(self):
        # Catches: a crash (no shutdown at all) losing the call, as it did with a pipe to the host.
        with self.make_stub():
            call = self.new_call()
            host = self.root / 'host.py'
            host.write_text(f'''
import asyncio, sys
sys.path.insert(0, {SRC!r})
from pathlib import Path
from unittest.mock import patch
from local_agent_coordinator import native_adapters as native
async def main():
    with patch.object(native.adapters, 'find_claude', return_value={str(self.stub)!r}):
        await native.invoke_native('claude', 'the prompt', Path({str(self.root)!r}), permission='full_access',
                                   response_schema={SCHEMA!r}, receipt_dir=Path({str(self.receipts)!r}),
                                   durable=native.NativeCall({str(call.directory)!r}))
asyncio.run(main())
''')
            process = subprocess.Popen([sys.executable, str(host)], start_new_session=True)
            self.cleanup_pids.append(process.pid)
            await until(lambda: (call.directory / 'read.json').exists(), message='the host never read the call')
            process.kill()
            process.wait()
            [pid] = self.started_pids()
            self.assertFalse(gone(pid))
            self.assertEqual(native.inspect_native_call(call.directory), 'running')
            self.gate.touch()
            activity = []
            result = await native.resume_native(native.NativeCall(call.directory), on_activity=activity.append)
        self.assertEqual(result['status'], 'completed', result.get('failure_code'))
        self.assertEqual(json.loads(result['text']), FINAL)
        self.assertEqual(result['native_execution']['tool_calls'], 10)
        self.assertTrue(result['cleanup_confirmed'])
        self.assertEqual(self.started_pids(), [pid])

    async def test_replacing_the_runner_file_mid_call_does_not_stop_it(self):
        # Catches: the runner needing its own file after it started (an upgrade deletes the old app).
        copy = self.root / 'runner-copy.py'
        shutil.copy(native._RUNNER, copy)
        with self.make_stub(), patch.object(native, '_RUNNER', copy):
            call, activity = self.new_call(), []
            task = self.start(call, activity)
            await until(lambda: len(activity) >= 2)
            await self.detach(task, call)
            copy.unlink()
            self.gate.touch()
            await until(lambda: (call.directory / 'exit.json').exists())
            result = await native.resume_native(native.NativeCall(call.directory))
        self.assertEqual(result['status'], 'completed', result.get('failure_code'))


if __name__ == '__main__':
    unittest.main()
