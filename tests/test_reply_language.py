"""Partners answer in the user's language even when Beanest writes the call itself."""
import unittest
from uuid import uuid4

import test_long_team_result_http as http
import test_native_permission_policy_http as policy
import test_native_room_service as native


class ReplyLanguageTests(unittest.TestCase):
    request = http.LongTeamResultHTTPTests.request
    tearDown = http.LongTeamResultHTTPTests.tearDown
    settled = http.LongTeamResultHTTPTests.settled
    setUp = policy.NativePermissionPolicyHTTPTests.setUp
    handler = policy.NativePermissionPolicyHTTPTests.handler

    def test_recovery_inspection_names_whose_language_to_reply_in(self):
        # Catches: the recovery inspection call is written by Beanest in English and only said
        # "Reply in the user's language", so both 九烛 partners answered a Chinese room in English.
        # Catches too: progress notes during work ("Now edit the recording script.") slipping into English.
        import test_native_multi_partial_recovery as recovery
        seed = recovery.NativeMultiPartialRecoveryTests()
        seed.service, seed.fake = self.service, self.native
        seed.registration = {"project": {"id": self.project_id}}
        before, _ = self.server.runner.call(seed.interrupted_pair)
        original = self.handler

        def inspect(agent, context, cwd):
            if context.get("native_partial_inspection"):
                return native.native_reply(context, [{"type": "complete", "task_id": context["task"]["id"],
                                                       "result": "Read retained bytes; nothing replayed."}])
            return original(agent, context, cwd)

        self.native.handler = inspect
        start = len(self.native.calls)
        code, value = self.request("POST", f"/api/rooms/{before['room']['id']}/messages", {
            "text": "继续", "target": "all", "request_id": str(uuid4()), "intent": "continue",
            "binding": before["continuation"]["binding"]})
        self.assertEqual(code, 200, value)
        self.settled(before["room"]["id"])
        calls = self.native.calls[start:]
        inspections = [call for call in calls if call["context"].get("native_partial_inspection")]
        work = [call for call in calls if call["context"]["job"]["job_phase"] == "work"
                and not call["context"].get("native_partial_inspection")]
        self.assertEqual(len(inspections), 2)
        self.assertTrue(work, "the room went back to work after the inspection")
        for call in inspections + work:
            self.assertIn("Write every message to the room, short progress notes included, in the language the user writes "
                          "their goal and messages in, even though Beanest's own instructions to you are in English.", call["prompt"])
            self.assertNotIn("Reply in the user's language.", call["prompt"])


if __name__ == "__main__":
    unittest.main()
