"""A pause the user takes back before it lands reads as work going on, not as a stop."""
import asyncio
import unittest

from tests import test_checkpoint_revisions as revisions
from tests import test_native_room_service as fixtures


class WithdrawnPauseViewTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.NativeRoomServiceTests.asyncSetUp
    asyncTearDown = fixtures.NativeRoomServiceTests.asyncTearDown
    settle = fixtures.NativeRoomServiceTests.settle
    handler = fixtures.NativeRoomServiceTests.handler
    create = revisions.CheckpointRevisionTests.create

    async def listed(self, room):
        return next(entry for entry in (await self.service.list_rooms())["rooms"] if entry["id"] == room)

    async def test_resume_sent_during_the_last_call_shows_as_carrying_on_and_then_carries_on(self):
        # Catches: 九烛 rooms whose pause was taken back during a long call kept showing
        # "正在暂停，等待当前处理结束", and the list filed the room under 已停止, for over an hour.
        original, started, release = self.handler, asyncio.Event(), asyncio.Event()

        async def handler(agent, context, cwd):
            if context["job"]["job_phase"] == "work" and not release.is_set():
                started.set()
                await release.wait()
            return original(agent, context, cwd)

        self.fake.handler = handler
        created = await self.create()
        room, objective = created["room"]["id"], created["objective"]["id"]
        await asyncio.wait_for(started.wait(), 30)  # Only bounds a failure.
        await self.service.objective_action(room, "pause", "pause-during-work", objective_id=objective)

        pausing, entry = await self.service.read_room(room), await self.listed(room)
        self.assertEqual((pausing["objective"]["status"], pausing["objective"]["pause_requested"]), ("paused", True))
        self.assertIs(pausing["objective"]["resume_requested"], False)
        self.assertEqual(str(pausing["collaboration"]["outcome"]["reason"]), "当前调用结束后暂停。")
        self.assertIs(entry["objective_pause_requested"], True)
        self.assertIs(entry["objective_resume_requested"], False)
        self.assertIs(entry["work_activity"]["draining"], True)

        await self.service.objective_action(room, "resume", "resume-during-work", objective_id=objective,
                                           _request_identity=["withdrawn-pause-test", room, objective])
        withdrawn, entry = await self.service.read_room(room), await self.listed(room)
        self.assertEqual((withdrawn["objective"]["status"], withdrawn["objective"]["pause_requested"]), ("paused", True))
        self.assertIs(withdrawn["objective"]["resume_requested"], True)
        self.assertEqual(str(withdrawn["collaboration"]["outcome"]["reason"]), "暂停已撤销，当前调用结束后接着推进。")
        self.assertEqual(str(withdrawn["collaboration"]["outcome"]["next_action"]), "不用再点继续。")
        self.assertIs(entry["objective_pause_requested"], True)
        self.assertIs(entry["objective_resume_requested"], True)
        self.assertEqual(entry["work_activity"]["state"], "working")
        self.assertIs(entry["work_activity"]["draining"], False)

        calls = len(self.fake.calls)
        release.set()
        await self.settle()
        after, entry = await self.service.read_room(room), await self.listed(room)
        self.assertNotEqual(after["objective"]["status"], "paused")
        self.assertIs(after["objective"]["pause_requested"], False)
        self.assertIs(after["objective"]["resume_requested"], False)
        self.assertIs(entry["objective_resume_requested"], False)
        self.assertGreater(len(self.fake.calls), calls)  # Work went on past the call that was running.


if __name__ == "__main__":
    unittest.main()
