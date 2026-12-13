"""While partners sort out a block for the team, the room is running, not waiting for the user.

Real case: a partner blocked its task for the team to sort out; for the moment between that call
finishing and its cleanup being confirmed, the room was recorded as needs_user and then running
again. Real SQLite task boards; the provider transport is fake.
"""
import unittest

from tests import test_partner_resolved_blocks as blocks
from tests import test_team_store as fixtures

STAGING = {"type": "block", "task_id": None, "cause": "external_dependency",
           "reason": "The exclusive test lease is held by another room's measurement."}


class ReplanWaitStatus(blocks.PartnerResolvedBlockStoreTests):
    # The block cases run in test_partner_resolved_blocks; here only the case below.
    locals().update({name: None for name in dir(blocks.PartnerResolvedBlockStoreTests) if name.startswith("test_")})

    def statuses(self, room):
        return [event["status"] for event in self.events(room, "room_status")]

    def test_blocks_for_the_team_are_not_shown_as_needing_the_user(self):
        # Catches the false "needs you" while partners sort out a team block, before or after the
        # blocking call's cleanup is confirmed.
        room = self.plan(paths=True)
        peer, main = self.store.claim(room, "codex"), self.store.claim(room, "claude")
        self.finish(peer, [{**STAGING, "task_id": peer["team"]["task_id"]}])
        before = len(self.statuses(room))
        fixtures.TeamStoreTests.finish(self, main, [{**STAGING, "task_id": main["team"]["task_id"]}])
        # The call is finished and its cleanup not yet confirmed; the partner asked about the first block is busy.
        snapshot = self.store.snapshot(room)
        self.assertEqual([(job["provider"], job["kind"]) for job in snapshot["jobs"] if job["status"] in {"queued", "working"}],
                         [("codex", "team_user")])
        self.assertEqual(snapshot["objective"]["status"], "running")
        self.assertEqual(snapshot["room"]["status"], "running")
        self.assertNotIn("needs_user", self.statuses(room)[before:])
        self.store.record_job_cleanup(main["id"], confirmed=True)
        self.store.reconcile_team(room)
        self.assertEqual(self.events(room, "internal_replan_started"), [])
        self.assertEqual(self.store.snapshot(room)["room"]["status"], "running")
        self.assertNotIn("needs_user", self.statuses(room)[before:])

    def test_a_task_waiting_for_the_user_still_shows_as_needing_the_user(self):
        # Catches the fix hiding a real question: a block for the user's decision is not a replan.
        room = self.plan(paths=True)
        peer, main = self.store.claim(room, "codex"), self.store.claim(room, "claude")
        self.finish(peer, [{"type": "block", "task_id": peer["team"]["task_id"], "cause": "user_decision",
                            "reason": "Keep the old dash lock or drop it?"}])
        self.finish(main, [{"type": "block", "task_id": main["team"]["task_id"], "cause": "user_decision",
                            "reason": "Which seed should the drill use?"}])
        self.assertEqual(self.store.snapshot(room)["room"]["status"], "needs_user")


if __name__ == "__main__":
    unittest.main()
