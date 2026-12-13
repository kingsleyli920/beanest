"""Typed internal coordination across real HTTP/SQLite and owned fake ACP."""
import asyncio
import hashlib
from pathlib import Path
import threading
from uuid import uuid4
import unittest
from unittest.mock import patch

from local_agent_coordinator.team_store import TeamStore

from test_native_help_scope_http import HelpScopeFixture
from test_native_room_service import native_reply
from test_team_store import proposal


class InternalReplanFixture(HelpScopeFixture):
    def __init__(self, cause='coordination_required', *, escape=False, repeat=False, hold_new=False):
        super().__init__()
        self.cause, self.escape, self.repeat = cause, escape, repeat
        self.release_new = threading.Event()
        if not hold_new:
            self.release_new.set()
        self.new_work_started = threading.Event()
        self.new_context = None
        self.replan_prompts = []
        self.initial_bytes = b'Fictional retained integration note.\n'
        self.original_readme_hash = hashlib.sha256((self.source / 'README.md').read_bytes()).hexdigest()
        self.before_replan_metadata = None
        self.new_private_baseline_hash = None

    def close(self):
        self.release_new.set()
        super().close()

    async def invoke(self, agent, prompt, cwd, session_id=None, **options):
        import json
        context = json.loads(prompt.split('CONTEXT DATA:\n', 1)[1])
        if context['job']['job_phase'] == 'work' and context.get('task', {}).get('id') == 'T4':
            self.new_context = context
            self.new_private_baseline_hash = hashlib.sha256((Path(cwd) / 'README.md').read_bytes()).hexdigest()
            self.new_work_started.set()
            while not self.release_new.is_set():
                await asyncio.sleep(.005)
        return await super().invoke(agent, prompt, cwd, session_id=session_id, **options)

    def reply(self, agent, context, cwd):
        phase, task = context['job']['job_phase'], context.get('task')
        board = context['team']['tasks']
        if phase == 'user' and self.t3_calls:
            # The block goes to one partner; the new permission comes only from its ordinary
            # proposal, which becomes the blocked task's prerequisite, never from the block.
            self.replan_prompts.append(context['job']['text'])
            commands = []
            if not any(item['id'] == 'T4' for item in board):
                commands = [proposal('T4', paths=['README.md'])]
            return native_reply(context, commands)
        if phase == 'work' and task['id'] == 'T3':
            self.work_tasks.append('T3')
            destination = Path(cwd) / 'final.md'
            if not destination.exists():
                destination.write_bytes(self.initial_bytes)
            self.private_hashes.append(hashlib.sha256(destination.read_bytes()).hexdigest())
            if len(self.t3_calls) == 1 or self.repeat:
                if self.before_replan_metadata is None:
                    self.before_replan_metadata = self.service._project(self.room_id).metadata_for_paths(['README.md'])
                if self.escape:
                    (Path(cwd) / 'README.md').write_text('Outside the currently assigned scope.\n')
                return native_reply(context, [{'type': 'block', 'task_id': 'T3', 'cause': self.cause,
                    'reason': 'A separate owned regression task is needed within the existing fictional goal.'}])
            return native_reply(context, [{'type': 'complete', 'task_id': 'T3', 'result': 'Reviewed new regression result and retained integration bytes.'}],
                                unchanged=[{'path': 'final.md', 'reason': 'Preserved exact integration bytes.'}])
        if phase == 'work' and task['id'] == 'T4':
            self.work_tasks.append('T4')
            (Path(cwd) / 'README.md').write_text('Fictional newly authorized regression evidence.\n')
            return native_reply(context, [{'type': 'complete', 'task_id': 'T4', 'result': 'New regression evidence ready for independent review.'}])
        return super().reply(agent, context, cwd)


class OverlappingPrerequisiteFixture(InternalReplanFixture):
    """The author's prerequisite lists an accepted task's path with no dependency on it."""
    def __init__(self):
        super().__init__()
        self.overlaps = 0

    def reply(self, agent, context, cwd):
        board = context['team']['tasks']
        if context['job']['job_phase'] == 'user' and self.t3_calls and not any(item['id'] == 'T4' for item in board):
            self.overlaps += 1
            self.replan_prompts.append(context['job']['text'])
            # peer.md belongs to accepted T2; the new task neither depends on it nor it on T4.
            return native_reply(context, [proposal('T4', paths=['peer.md'])])
        return super().reply(agent, context, cwd)


class DanglingPrerequisiteFixture(InternalReplanFixture):
    """The asked partner's prerequisite depends on a task that is not on the board (a reply mistake)."""
    def __init__(self, *, repeat_mistake=False):
        super().__init__()
        self.repeat_mistake = repeat_mistake
        self.mistakes = 0

    def reply(self, agent, context, cwd):
        board = context['team']['tasks']
        if (context['job']['job_phase'] == 'user' and self.t3_calls
                and not any(item['id'] == 'T4' for item in board)
                and (self.repeat_mistake or 'Every dependency must name a task' not in context['job']['text'])):
            self.mistakes += 1
            self.replan_prompts.append(context['job']['text'])
            return native_reply(context, [proposal('T4', paths=['README.md'], dependencies=['T9'])])
        return super().reply(agent, context, cwd)


class InternalReplanHTTPTests(unittest.TestCase):
    def fixture(self, *args, **options):
        fixture = InternalReplanFixture(*args, **options)
        self.addCleanup(fixture.close)
        return fixture

    def test_typed_replan_uses_normal_author_claim_ready_and_retains_accepted_work(self):
        fixture = self.fixture(hold_new=True)
        fixture.create()
        held = fixture.wait(lambda snapshot: fixture.new_work_started.is_set())
        tasks = {task['id']: task for task in held['team']['tasks']}
        self.assertEqual({key: tasks[key]['status'] for key in ('T1', 'T2')}, {'T1': 'accepted', 'T2': 'accepted'})
        accepted = {key: {field: tasks[key][field] for field in ('owner', 'result_version', 'result_digest')}
                    for key in ('T1', 'T2')}
        self.assertEqual(len(fixture.t3_calls), 1)
        self.assertEqual(tasks['T3']['owner'], 'kimi')
        self.assertEqual(tasks['T3']['write_paths'], ['final.md'])
        self.assertIn('T4', tasks['T3']['dependencies'])
        self.assertEqual(fixture.new_context['task']['write_paths'], ['README.md'])
        self.assertEqual(len(fixture.before_replan_metadata), 1)
        self.assertIsNone(fixture.before_replan_metadata[0]['owner'])
        self.assertTrue(fixture.before_replan_metadata[0]['text'])
        self.assertEqual(fixture.before_replan_metadata[0]['sha256'], fixture.original_readme_hash)
        self.assertEqual(fixture.new_private_baseline_hash, fixture.original_readme_hash)
        grants = fixture.service.store.ownership_grant(fixture.new_context['job']['id'])
        # An unowned baseline goes to whoever does the new task without a foreign-owner transfer grant.
        self.assertEqual(grants, {})
        self.assertEqual(tasks['T4']['owner'], fixture.new_context['self'])
        self.assertNotIn('README.md', fixture.service.store.ownership_grant(fixture.t3_calls[0]['job_id']))
        self.assertTrue(fixture.replan_prompts)
        self.assertFalse(any(event['kind'] == 'objective_decision_required' for event in held['events']))
        fixture.release_new.set()
        final = fixture.settled()
        self.assertEqual(final['objective']['status'], 'complete', final['team'])
        tasks = {task['id']: task for task in final['team']['tasks']}
        self.assertTrue(all(task['status'] == 'accepted' for task in tasks.values()))
        for key in ('T1', 'T2'):
            self.assertEqual({field: tasks[key][field] for field in accepted[key]}, accepted[key])
            self.assertEqual(fixture.work_tasks.count(key), 1)
        self.assertEqual(fixture.work_tasks.count('T4'), 1)
        self.assertEqual(len(fixture.t3_calls), 2)
        self.assertEqual(len(set(fixture.private_hashes)), 1)
        self.assertTrue(all(call['permission'] == 'full_access' for call in fixture.calls))
        self.assertFalse(any(member['identity_uncertain'] for member in final['members']))
        self.assertTrue(all(item['result']['native_execution']['cleanup_confirmed'] for item in fixture.results))

    def test_prerequisite_listing_an_existing_tasks_path_is_accepted_as_sent(self):
        # Catches: an internal-replan proposal listing another task's path with no dependency
        # being refused (team_write_path_conflict) and sent back for a correction round.
        fixture = OverlappingPrerequisiteFixture()
        self.addCleanup(fixture.close)
        fixture.create()
        final = fixture.settled()
        self.assertEqual(final['objective']['status'], 'complete', final['team'])
        self.assertEqual(fixture.overlaps, 1)
        corrections = [event['code'] for event in final['events'] if event['kind'] == 'format_correction_queued']
        self.assertEqual(corrections, [])
        self.assertFalse(any(event['kind'] == 'objective_stopped' for event in final['events']))
        tasks = {task['id']: task for task in final['team']['tasks']}
        self.assertEqual(tasks['T4']['write_paths'], ['peer.md', 'README.md'])
        self.assertEqual(tasks['T4']['dependencies'], [])
        self.assertEqual(tasks['T2']['write_paths'], ['peer.md'])
        self.assertTrue(all(task['status'] == 'accepted' for task in tasks.values()))

    def paused_on_a_repeated_overlap(self):
        """The asked partner's prerequisite repeats one reply mistake; the room pauses, it never stops."""
        fixture = DanglingPrerequisiteFixture(repeat_mistake=True)
        self.addCleanup(fixture.close)
        fixture.create()
        paused = fixture.settled()
        self.assertEqual((paused['objective']['status'], paused['objective']['stop_reason'], paused['stop_kind']),
                         ('needs_user', 'objective_decision_required', 'auto'), paused['team'])
        self.assertEqual(paused['team']['phase'], 'working')
        return fixture, paused

    def test_prerequisite_repeating_the_overlap_pauses_for_the_host_instead_of_hanging_or_stopping(self):
        # Catches: after its one correction was refused as repeated evidence, the asked partner
        # was left with nothing queued, or the refusal stopped the whole room.
        fixture, paused = self.paused_on_a_repeated_overlap()
        self.assertEqual(fixture.mistakes, 2)
        self.assertFalse(any(job['status'] in {'queued', 'working'} for job in paused['jobs']))
        self.assertFalse(any(task['id'] == 'T4' for task in paused['team']['tasks']))
        self.assertEqual([(job['kind'], job['error']) for job in paused['jobs'] if job['error']],
                         [('team_user', 'invalid_team_dependencies'), ('team_user', 'invalid_team_dependencies')])
        self.assertFalse(any(event['kind'] == 'objective_stopped' for event in paused['events']))

    def test_answering_a_paused_block_offers_it_again_and_the_room_finishes(self):
        # Catches: a room paused on a block the partners resolve staying stuck once answered,
        # or the answer sending the board back to planning.
        fixture, paused = self.paused_on_a_repeated_overlap()
        fixture.repeat_mistake = False
        objective = paused['objective']
        code, response = fixture.request('POST', f'/api/rooms/{fixture.room_id}/answer', {
            **objective['next_step']['binding'], 'request_id': str(uuid4()),
            'objective_id': objective['id'], 'text': '继续'})
        self.assertEqual(code, 200, response)
        final = fixture.wait(lambda snapshot: snapshot['objective']['status'] != 'running'
                             and not any(job['status'] in {'queued', 'working'} for job in snapshot['jobs']))
        self.assertEqual(final['objective']['status'], 'complete', (final['objective'], final['team']))
        self.assertEqual(final['current_run']['id'], paused['current_run']['id'])
        self.assertEqual(len([event for event in final['events'] if event['kind'] == 'blocked_tasks_offered']), 2)
        self.assertFalse(any(event['kind'] == 'internal_replan_started' for event in final['events']))
        tasks = {task['id']: task for task in final['team']['tasks']}
        self.assertEqual(tasks['T4']['write_paths'], ['README.md'])
        self.assertIn('T4', tasks['T3']['dependencies'])
        self.assertTrue(all(task['status'] == 'accepted' for task in tasks.values()))
        self.assertEqual(fixture.work_tasks.count('T1'), 1)
        self.assertEqual(fixture.work_tasks.count('T2'), 1)

    def test_a_block_carried_with_an_old_whole_team_replan_revision_is_offered_in_the_new_run(self):
        # Catches: a carried block still bound to a whole-team replan revision an older release
        # recorded; the new run never offered it and the room waited for nothing.
        fixture, paused = self.paused_on_a_repeated_overlap()
        code, cancelled = fixture.request('POST', f'/api/rooms/{fixture.room_id}/cancel', {})
        self.assertEqual(code, 200, cancelled)
        stopped = fixture.settled()
        carry = TeamStore.carry_unfinished

        def legacy_carry(team, db, room_id, source_run_id, target_run_id, **options):
            # The older release left the planning revision of its whole-team replan on the task.
            carry(team, db, room_id, source_run_id, target_run_id, **options)
            db.execute("UPDATE shared_tasks SET internal_replan_revision=0 WHERE room_id=? AND run_id=? AND status='blocked'",
                       (room_id, target_run_id))
        fixture.repeat_mistake = False
        with patch.object(TeamStore, 'carry_unfinished', legacy_carry):
            code, response = fixture.request('POST', f'/api/rooms/{fixture.room_id}/messages', {
                'text': '继续', 'target': 'all', 'request_id': str(uuid4()),
                'intent': 'continue', 'binding': stopped['continuation']['binding']})
            self.assertEqual(code, 200, response)
            final = fixture.wait(lambda snapshot: snapshot['current_run']['id'] != stopped['current_run']['id']
                                 and snapshot['objective']['status'] != 'running'
                                 and not any(job['status'] in {'queued', 'working'} for job in snapshot['jobs']))
        self.assertEqual(final['objective']['status'], 'complete', (final['objective'], final['team']))
        run = final['current_run']['id']
        self.assertTrue(any(event['kind'] == 'blocked_tasks_offered' and event.get('run_id') == run
                            for event in final['events']))
        self.assertFalse(any(event['kind'] == 'objective_decision_required' and event.get('run_id') == run
                             for event in final['events']))
        tasks = {task['id']: task for task in final['team']['tasks']}
        self.assertEqual(tasks['T4']['write_paths'], ['README.md'])
        self.assertIn('T4', tasks['T3']['dependencies'])
        self.assertTrue(all(task['status'] == 'accepted' for task in tasks.values()))

    def test_real_permission_and_user_decision_are_not_relabelled_by_reason_text(self):
        for cause in ('permission_required', 'user_decision'):
            with self.subTest(cause=cause):
                fixture = self.fixture(cause)
                fixture.create()
                final = fixture.settled()
                self.assertEqual(final['objective']['stop_reason'], 'objective_decision_required')
                tasks = {task['id']: task for task in final['team']['tasks']}
                self.assertEqual(tasks['T3']['block_cause'], cause)
                self.assertEqual(tasks['T3']['status'], 'blocked')
                self.assertNotIn('T4', tasks)
                self.assertEqual(len(fixture.t3_calls), 1)
                self.assertFalse(fixture.replan_prompts)

    def test_a_free_file_edited_while_asking_for_a_replan_joins_the_task_and_nothing_stops(self):
        # Catches the team stopping because the call that asked for a new task
        # had also edited a file nobody held yet.
        fixture = self.fixture(escape=True)
        fixture.create()
        final = fixture.settled()
        self.assertEqual(final['objective']['status'], 'complete', final['team'])
        self.assertFalse(any(job['error'] for job in final['jobs']))
        tasks = {task['id']: task for task in final['team']['tasks']}
        self.assertEqual(tasks['T3']['write_paths'], ['final.md', 'README.md'])
        self.assertEqual(tasks['T4']['write_paths'], ['README.md'])
        self.assertTrue(all(task['status'] == 'accepted' for task in tasks.values()))
        self.assertEqual(fixture.service._project(fixture.room_id).files_for_paths(['README.md'])[0]['content'],
                         'Fictional newly authorized regression evidence.\n')

    def test_same_coordination_request_cannot_cycle_without_new_progress(self):
        fixture = self.fixture(repeat=True)
        fixture.create()
        final = fixture.settled()
        self.assertNotEqual(final['objective']['status'], 'running')
        self.assertLessEqual(len(fixture.t3_calls), 4)
        self.assertLessEqual(fixture.work_tasks.count('T4'), 1)
        self.assertFalse(any(job['status'] in {'queued', 'working'} for job in final['jobs']))
        self.assertIn(final['team']['stop_reason'], {'objective_no_progress', 'team_plan_stalled'})
        self.assertTrue(any(event.get('code') == 'objective_repeated_evidence' for event in final['events']))
