"""A free partner with nothing ready is asked for the goal's next work instead of waiting with the board.

Fictional project and partners on real SQLite. The board mirrors a real room: one sample waits
for the user's decision, another is under review, and the next steps each wait on one of them.
"""
import unittest

from tests import test_team_store as fixtures

proposal = fixtures.proposal


class FreePartnerNextWorkTests(unittest.TestCase):
    setUp = fixtures.TeamStoreTests.setUp
    tearDown = fixtures.TeamStoreTests.tearDown
    task = fixtures.TeamStoreTests.task

    def finish(self, job, commands):
        fixtures.TeamStoreTests.finish(self, job, commands)
        self.store.record_job_cleanup(job["id"], confirmed=True)
        self.store.reconcile_team(job["room_id"])

    def events(self, room, kind):
        return [event for event in self.store.snapshot(room)["events"] if event["kind"] == kind]

    def stalled_board(self, **room_options):
        """melee blocked for the user, area under codex's review, both follow-ups waiting; claude free."""
        room = self.store.create_room("Give every skill a readable effect", "claude", "request-1", collaboration=True,
                                      participants=["claude", "codex"], **room_options)[0]
        author, peer = self.store.claim(room, "claude"), self.store.claim(room, "codex")
        self.finish(author, [proposal("melee", paths=["melee.json"]), proposal("area", paths=["area.json"]),
                             proposal("area_record", dependencies=["area"], paths=["area.md"]),
                             proposal("melee_port", dependencies=["melee"], paths=["melee_port.json"]),
                             {"type": "plan_ready"}])
        self.finish(peer, [{"type": "plan_ready"}])
        works = {job["team"]["task_id"]: job for job in (self.store.claim(room, member) for member in ("claude", "codex"))}
        self.assertEqual(sorted(works), ["area", "melee"])
        melee, area = works["melee"], works["area"]
        self.finish(melee, [{"type": "block", "task_id": "melee", "cause": "user_decision",
                             "reason": "The production workflow needs the user to approve the preview first.",
                             "question": "Port this preview into the trial branch?",
                             "options": [{"label": "Port it", "effect": "Port and record it.", "recommended": True},
                                         {"label": "Adjust first", "effect": "Keep editing the preview."}]}])
        self.finish(area, [{"type": "complete", "task_id": area["team"]["task_id"], "result": "Ported to the trial branch."}])
        review = self.store.claim(room, melee["provider"])
        self.assertEqual((review["kind"], review["team"]["task_id"]), ("team_review", "area"))
        return room, area["provider"], melee["provider"]

    def test_a_free_partner_is_asked_for_independent_work_once_while_every_task_waits(self):
        # Catches the real room where a partner sent its sample to review and sat idle, and the room then
        # stopped for half a day on two preview questions while the goal still had samples to make. Also
        # catches asking in a round too young to need it, asking twice about the same board, and the
        # proposal not going straight to a free partner.
        room, free, reviewer = self.stalled_board(execution_policy={"mode": "autonomous"})
        self.assertIsNone(self.store.claim(room, free), "a round only seconds old is not worth a question")
        self.assertEqual(self.events(room, "next_work_offered"), [])

        self.now += 300
        self.store.reconcile_team(room)
        self.assertEqual([(event["provider"], event["tasks"]) for event in self.events(room, "next_work_offered")],
                         [(free, ["area", "area_record", "melee", "melee_port"])])
        asked = self.store.claim(room, free)
        self.assertEqual(asked["kind"], "team_user")
        self.assertIn("nothing on the board is ready for anyone", asked["text"])
        self.assertIn("- melee (waiting for the user's decision): Deliver melee", asked["text"])
        self.assertIn("- area (being reviewed by " + reviewer + "): Deliver area", asked["text"])
        self.assertIn("- area_record (waiting for area): Deliver area_record", asked["text"])
        self.assertIn("- melee_port (waiting for melee): Deliver melee_port", asked["text"])
        self.assertIn("The goal does not have to wait with them", asked["text"])

        self.finish(asked, [proposal("buff", paths=["buff.json"])])
        work = self.store.claim(room, free)
        self.assertEqual((work["kind"], work["team"]["task_id"]), ("team_work", "buff"))
        self.assertEqual(self.task(room, "melee")["status"], "blocked", "the user's question stays open meanwhile")

    def test_a_partner_that_says_everything_must_wait_is_not_asked_again_about_the_same_board(self):
        # Catches a free partner being asked on every hand-out and burning a call each time.
        room, free, _ = self.stalled_board(execution_policy={"mode": "autonomous"})
        self.now += 300
        self.store.reconcile_team(room)
        self.finish(self.store.claim(room, free), [])
        self.store.reconcile_team(room)
        self.assertEqual(len(self.events(room, "next_work_offered")), 1)
        self.assertIsNone(self.store.claim(room, free))

    def test_the_room_asks_the_user_only_after_the_free_partners_found_nothing_else_to_do(self):
        # Catches the room stopping to ask the user the moment the last call ends with every task left
        # waiting on them, and catches the question never coming once the partners have nothing else.
        room = self.store.create_room("Give every skill a readable effect", "claude", "request-2", collaboration=True,
                                      participants=["claude", "codex"], execution_policy={"mode": "autonomous"})[0]
        author, peer = self.store.claim(room, "claude"), self.store.claim(room, "codex")
        self.finish(author, [proposal("melee", paths=["melee.json"]),
                             proposal("melee_port", dependencies=["melee"], paths=["melee_port.json"]), {"type": "plan_ready"}])
        self.finish(peer, [{"type": "plan_ready"}])
        melee = next(job for job in (self.store.claim(room, member) for member in ("claude", "codex")) if job)
        self.now += 300
        self.finish(melee, [{"type": "block", "task_id": "melee", "cause": "user_decision",
                             "reason": "The preview needs the user's approval.", "question": "Port this preview?"}])
        current = self.store.snapshot(room)["current_run"]
        binding = {"run_id": current["id"], "revision": current["revision"], "digest": current["digest"]}
        self.assertEqual(len(self.events(room, "next_work_offered")), 1)
        self.assertFalse(self.store.require_task_decision(room, binding), "the room stopped while a partner was still looking")
        asked = next(job for job in (self.store.claim(room, member) for member in ("claude", "codex")) if job)
        self.assertEqual(asked["kind"], "team_user")
        self.finish(asked, [])
        self.assertTrue(self.store.require_task_decision(room, binding))
        self.assertEqual(self.store.snapshot(room)["objective"]["status"], "needs_user")

    def test_a_room_without_a_goal_never_looks_for_more_work(self):
        # Catches a room asked to do one thing being handed extra work it was never given.
        room, free, _ = self.stalled_board()
        self.now += 3600
        self.store.reconcile_team(room)
        self.assertEqual(self.events(room, "next_work_offered"), [])
        self.assertIsNone(self.store.claim(room, free))


if __name__ == "__main__":
    unittest.main()
