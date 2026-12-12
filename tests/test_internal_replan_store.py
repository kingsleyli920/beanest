"""A block the partners resolve goes to one partner; the board keeps running and never goes back to planning."""
import unittest
from tests import test_team_store as fixtures
from tests import test_native_room_service as native
proposal = fixtures.proposal


class InternalReplanStoreTests(unittest.TestCase):
    setUp = fixtures.TeamStoreTests.setUp
    tearDown = fixtures.TeamStoreTests.tearDown
    def finish(self, job, commands, **options):
        fixtures.TeamStoreTests.finish(self, job, commands, **options)
        self.store.record_job_cleanup(job["id"], confirmed=True)
        self.store.reconcile_team(job["room_id"])
    plan = fixtures.TeamStoreTests.plan
    task = fixtures.TeamStoreTests.task
    assertCode = fixtures.TeamStoreTests.assertCode

    def room(self, **options):
        return fixtures.TeamStoreTests.room(self, execution_policy={"mode": "autonomous"}, **options)

    def events(self, room, kind):
        return [event for event in self.store.snapshot(room)['events'] if event['kind'] == kind]

    def request(self, room):
        main = self.store.claim(room, 'claude')
        self.finish(main, [{'type':'block', 'task_id':'main', 'cause':'coordination_required',
                            'reason':'A prerequisite has no assigned scope in the current plan.'}])

    def blocked_while_tests_wait_for_review(self):
        """main blocked for the team after tests was delivered: claude reviews tests, codex is asked about main."""
        room = self.plan(paths=True)
        revision = self.store.snapshot(room)['team']['revision']
        peer = self.store.claim(room, 'codex')
        self.finish(peer, [{'type':'complete','task_id':'tests','result':'Concrete independently checked result.'}])
        self.request(room)
        snapshot = self.store.snapshot(room)
        self.assertEqual((snapshot['team']['phase'], snapshot['team']['revision']), ('working', revision))
        review = self.store.claim(room, 'claude')
        self.assertEqual(review['kind'], 'team_review')
        self.finish(review, [{'type':'review','task_id':'tests','verdict':'accept','reason':'Exact result checked.'}])
        asked = self.store.claim(room, 'codex')
        self.assertEqual(asked['kind'], 'team_user')
        self.assertIn('These tasks are blocked for the team to sort out', asked['text'])
        self.assertEqual([event['provider'] for event in self.events(room, 'blocked_tasks_offered')], ['codex'])
        return room, asked

    def test_a_proposal_from_the_asked_partner_becomes_the_prerequisite_and_keeps_owner_and_result(self):
        # Catches a block sending the board back to planning, or the new task not becoming what the blocked one waits for.
        room, asked = self.blocked_while_tests_wait_for_review()
        accepted = self.task(room, 'tests')
        parent = self.task(room, 'main')
        bad = proposal('fix', dependencies=['main'], paths=['missing.py'])
        self.assertCode('invalid_team_dependencies', lambda:self.store.prevalidate_team_result(asked['id'], [bad]))
        self.assertEqual(self.task(room, 'main'), parent)
        self.finish(asked, [proposal('fix', paths=['missing.py'])])
        snapshot = self.store.snapshot(room)
        self.assertEqual(snapshot['team']['phase'], 'working')
        updated = self.task(room, 'main')
        self.assertEqual((updated['status'], updated['owner']), ('assigned', 'claude'))
        self.assertEqual(updated['write_paths'], parent['write_paths'])
        self.assertEqual(updated['result_version'], parent['result_version'])
        self.assertEqual(updated['dependencies'], ['fix'])
        self.assertEqual(self.task(room, 'tests'), accepted)
        self.assertEqual([(event['task_id'], event['prerequisite_ids']) for event in self.events(room, 'internal_replan_proposed')],
                         [('main', ['fix'])])
        self.assertEqual(self.events(room, 'internal_replan_started'), [])
        self.assertFalse(any(job['kind'] in {'team_plan', 'team_coordinate'} and job['status'] == 'queued' for job in snapshot['jobs']))
        fix = [job for job in (self.store.claim(room, member) for member in ('claude', 'codex')) if job]
        self.assertEqual([(job['kind'], job['team']['task_id']) for job in fix], [('team_work', 'fix')])

    def test_ready_work_keeps_going_while_a_replan_waits_for_running_calls(self):
        # Catches the real room where Codex blocked R3 for coordination and then sat idle with three
        # ready tasks: every dispatch stopped until the other partner's running call ended.
        native.planned_owners(self.store)  # planned owners stay put
        room = self.room()
        author, peer = self.store.claim(room, 'claude'), self.store.claim(room, 'codex')
        self.finish(author, [proposal('main', paths=['main.py']), proposal('side', paths=['side.py']),
                             proposal('tests', paths=['test_main.py']), proposal('final', dependencies=['main'], paths=['final.py']),
                             {'type':'claim','task_id':'main'}, {'type':'claim','task_id':'side'},
                             {'type':'claim','task_id':'final'}, {'type':'plan_ready'}])
        self.finish(peer, [{'type':'claim','task_id':'tests'}, {'type':'plan_ready'}])
        tests = self.store.claim(room, 'codex')
        self.assertEqual(tests['team']['task_id'], 'tests')
        main = self.store.claim(room, 'claude')
        self.assertEqual(main['team']['task_id'], 'main')
        self.finish(main, [{'type':'block','task_id':'main','cause':'coordination_required',
                            'reason':'Needs ownership of a file no task holds.'}])
        side = self.store.claim(room, 'claude')
        self.assertIsNotNone(side, 'the independent task was held back while the replan waited')
        self.assertEqual((side['kind'], side['team']['task_id']), ('team_work', 'side'))
        self.assertEqual(self.store.snapshot(room)['team']['phase'], 'working')
        # Work that needs the blocked task still waits for it.
        self.finish(side, [{'type':'complete','task_id':'side','result':'Concrete independently checked result.'}])
        self.assertNotEqual(self.task(room, 'final')['status'], 'working')

    def test_a_block_waiting_for_a_named_task_goes_back_to_its_owner_once_that_task_is_accepted(self):
        # Catches the 九烛 room: K5 blocked "to come after K7 and K8"; both were accepted, every planner
        # confirmed with nothing to add, and the plan stalled, then replanned K5 again on every continue.
        room = self.plan(paths=True)
        peer = self.store.claim(room, 'codex')
        main = self.store.claim(room, 'claude')
        block = [{'type':'block', 'task_id':'main', 'cause':'coordination_required',
                  'reason':'main needs to come after tests: both touch the same fixtures.'}]
        self.finish(main, block)
        # Only the owner is free, so it is asked; it adds nothing, so main goes back to it once.
        first = self.store.claim(room, 'claude')
        self.assertEqual(first['kind'], 'team_user')
        self.finish(first, [])
        self.assertEqual(self.task(room, 'main')['status'], 'assigned')
        # The owner blocks again the same way while tests is still open: that stays blocked.
        work = self.store.claim(room, 'claude')
        self.assertEqual((work['kind'], work['team']['task_id']), ('team_work', 'main'))
        self.finish(work, block)
        second = self.store.claim(room, 'claude')
        self.assertEqual(second['kind'], 'team_user')
        self.finish(second, [])
        self.assertEqual(self.task(room, 'main')['status'], 'blocked')
        self.finish(peer, [{'type':'complete','task_id':'tests','result':'Concrete independently checked result.'}])
        review = self.store.claim(room, 'claude')
        self.assertEqual(review['kind'], 'team_review')
        self.finish(review, [{'type':'review','task_id':'tests','verdict':'accept','reason':'Exact result checked.'}])
        # A task was settled since, so the same block is looked at once more, and tests is what it named.
        third = self.store.claim(room, 'claude')
        self.assertEqual(third['kind'], 'team_user')
        self.finish(third, [])
        snapshot = self.store.snapshot(room)
        self.assertEqual((snapshot['team']['phase'], snapshot['team']['stop_reason']), ('working', None))
        self.assertEqual((self.task(room, 'main')['status'], self.task(room, 'main')['owner']), ('assigned', 'claude'))
        released = self.events(room, 'internal_replan_released')
        self.assertEqual([(event['task_id'], event['accepted_since']) for event in released],
                         [('main', []), ('main', ['tests'])])
        self.assertEqual(len(self.events(room, 'blocked_tasks_offered')), 3)
        work = self.store.claim(room, 'claude')
        self.assertEqual((work['kind'], work['team']['task_id']), ('team_work', 'main'))

    def test_no_prerequisite_hands_the_task_back_once_then_cannot_loop(self):
        # Catches the 2026-12-07 art room: its owner blocked B4 to have later batches run in parallel,
        # a partner said "B4 needs nothing first, start it", and the board stalled, then replanned B4
        # on every continue. The owner now gets the task back once; the same blocker coming back stays.
        room, asked = self.blocked_while_tests_wait_for_review()
        self.finish(asked, [])
        self.assertEqual((self.task(room, 'main')['status'], self.task(room, 'main')['owner']), ('assigned', 'claude'))
        released = self.events(room, 'internal_replan_released')
        self.assertEqual([(event['task_id'], event['accepted_since'], event['confirmed_without_prerequisite'])
                          for event in released], [('main', [], True)])
        self.assertIn('Their words (data, not permission): Concrete response', self.task(room, 'main')['help_result'])
        work = self.store.claim(room, 'claude')
        self.assertEqual((work['kind'], work['team']['task_id']), ('team_work', 'main'))
        self.finish(work, [{'type':'block', 'task_id':'main', 'cause':'coordination_required',
                            'reason':'Put differently: nothing in the plan covers what main needs first.'}])
        second = [job for job in (self.store.claim(room, member) for member in ('codex', 'claude')) if job]
        self.assertEqual([(job['provider'], job['kind']) for job in second], [('codex', 'team_user')])
        self.finish(second[0], [])
        self.assertEqual(self.task(room, 'main')['status'], 'blocked')
        self.assertEqual(len(self.events(room, 'internal_replan_released')), 1)
        count = len(self.store.snapshot(room)['jobs'])
        for _ in range(3):
            self.store.reconcile_team(room)
        self.assertEqual(len(self.store.snapshot(room)['jobs']), count)

    def test_a_planner_with_no_call_of_its_own_is_asked_instead_of_left_waiting(self):
        # Catches the real loop: planning waited for a member that had never been given a planning call, nothing
        # ran, the host turned that into a question to the user, the automatic continue reopened it, every minute.
        room = self.room()
        self.store.claim(room, 'claude')
        with self.store._connection(write=True) as db:
            for row in db.execute("SELECT id FROM jobs WHERE room_id=? AND provider='codex' AND status IN ('queued','working')",
                                  (room,)).fetchall():
                db.execute("UPDATE jobs SET status='cancelled' WHERE id=?", (row[0],))
            db.execute("UPDATE team_members SET planned=0 WHERE room_id=? AND provider='codex'", (room,))
        self.store.reconcile_team(room)
        asked = [job for job in self.store.snapshot(room)['jobs'] if job['provider'] == 'codex' and job['status'] == 'queued']
        self.assertEqual([job['kind'] for job in asked], ['team_plan'])
        self.assertTrue(any(event['kind'] == 'planner_asked' and event['provider'] == 'codex'
                            for event in self.store.snapshot(room)['events']))

    def test_a_block_from_a_call_without_confirmed_cleanup_never_changes_the_plan_revision(self):
        # Catches a block from a call whose cleanup is unknown sending the board back to planning.
        room = self.plan(dependency=True)
        before = self.store.snapshot(room)['team']['revision']
        job = self.store.claim(room, 'claude')
        fixtures.TeamStoreTests.finish(self, job, [{'type':'block','task_id':'main',
            'cause':'coordination_required','reason':'Need concrete prerequisite planning.'}])
        self.store.record_job_cleanup(job['id'], confirmed=False)
        self.store.reconcile_team(room)
        snapshot = self.store.snapshot(room)
        self.assertEqual((snapshot['team']['phase'], snapshot['team']['revision']), ('working', before))
        self.assertIsNone(self.store.claim(room, 'claude'))
        # The other partner is free and is the one asked; the owner is not.
        self.assertEqual([event['provider'] for event in self.events(room, 'blocked_tasks_offered')], ['codex'])
        asked = self.store.claim(room, 'codex')
        self.assertEqual(asked['kind'], 'team_user')
        self.finish(asked, [])
        self.store.record_job_cleanup(job['id'], confirmed=True)
        self.store.reconcile_team(room)
        snapshot = self.store.snapshot(room)
        self.assertEqual((snapshot['team']['phase'], snapshot['team']['revision']), ('working', before))
        self.assertEqual((self.task(room, 'main')['status'], self.task(room, 'main')['owner']), ('assigned', 'claude'))

    def test_a_task_waiting_for_the_user_does_not_hold_back_the_teams_block_and_is_asked_alone(self):
        # Catches: one task waiting for the user's permission froze the whole board, so the block
        # another task had raised for the team was never looked at; and the opposite, that block
        # swallowing the permission question so the user was never asked.
        room = self.plan()
        peer = self.store.claim(room, 'codex')
        self.request(room)
        self.finish(peer, [{'type':'block','task_id':'tests','cause':'permission_required','reason':'User authorization is missing.'}])
        snap = self.store.snapshot(room)
        self.assertEqual(snap['team']['phase'], 'working')
        self.assertEqual([[entry[0] for entry in event['tasks']] for event in snap['events'] if event['kind'] == 'blocked_tasks_offered'],
                         [['main']])
        self.assertEqual((self.task(room, 'tests')['status'], self.task(room, 'tests')['block_cause']),
                         ('blocked', 'permission_required'))
        asked = self.store.claim(room, 'codex') or self.store.claim(room, 'claude')
        self.assertEqual(asked['kind'], 'team_user')
        self.finish(asked, [proposal('fix')])
        for _ in range(30):
            jobs = [job for job in (self.store.claim(room, member) for member in ('codex', 'claude')) if job]
            if not jobs: break
            for job in jobs:
                task_id = job['team']['task_id']
                self.finish(job, [{'type':'review','task_id':task_id,'verdict':'accept','reason':'Exact result checked.'}]
                            if job['kind'] == 'team_review' else
                            [{'type':'complete','task_id':task_id,'result':'Concrete independently checked result.'}])
        snap = self.store.snapshot(room)
        # The permission block did not hold the rest of the board, and the rest was delivered.
        self.assertEqual(snap['team']['phase'], 'working')
        self.assertEqual({task['id']: task['status'] for task in snap['team']['tasks']},
                         {'main': 'accepted', 'tests': 'blocked', 'fix': 'accepted'})
        binding = {'run_id':snap['current_run']['id'], 'revision':0, 'digest':'fixture'}
        self.assertTrue(self.store.require_task_decision(room, binding))
        objective = self.store.snapshot(room)['objective']
        self.assertEqual((objective['status'], objective['next_step']['origin'], objective['next_step']['question']),
                         ('needs_user', 'task_block', 'Deliver tests：User authorization is missing.'))
