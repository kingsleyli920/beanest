"""Continuing a stopped room whose project folder cannot be read says so, instead of failing inside.

Found while running a copy of a real room: its folder had the wrong
permissions, the page offered "continue", and the continue died on
KeyError: 'files' because the room's state carries no file list when the
folder is unreadable. The user saw an internal error with nothing to act on.

Real SQLite, real project folder and the service's own job loop; only the CLI is
a test double (see test_milestone_handoff).
"""
import uuid

from local_agent_coordinator.room_contract import RoomError
from tests import test_session_moves_past_blocked_and_abandoned as moves


class ContinueWithoutProject(moves.BlockedTask):
    test_a_task_put_down_blocked_sends_the_next_task_to_a_new_session_that_is_told_what_it_waits_for = None
    test_coming_back_to_a_task_put_down_blocked_after_another_task_starts_a_new_session = None

    async def continue_room(self, state, text="Go on."):
        return await self.service.send_message(state["room"]["id"], text, "all", str(uuid.uuid4()),
                                               intent="continue", binding=state["continuation"]["binding"])

    async def test_a_missing_project_folder_is_named_and_the_room_goes_on_once_it_is_back(self):
        # Catches the continue reading a file list the unreadable project does not have (KeyError: 'files'),
        # the page offering a continue that cannot start, and the user's words being lost with it.
        state = await self.room()
        room_id, binding = state["room"]["id"], state["continuation"]["binding"]
        folder = self.service.workspace.parent / "folder-artifacts" / room_id
        away = folder.with_name(folder.name + ".moved")
        self.assertTrue(folder.is_dir())
        folder.rename(away)
        self.service._projects.pop(room_id, None)
        try:
            unreadable = await self.service.read_room(room_id)
            self.assertEqual(unreadable["project"], {"available": False, "error": "project_unknown_workspace",
                                                    "execution": "disabled"})
            self.assertEqual((unreadable["continuation"]["can_send"], unreadable["continuation"]["reason"]),
                             (False, "project_unknown_workspace"))
            with self.assertRaises(RoomError) as refused:
                await self.service._recover_native(room_id, str(uuid.uuid4()), **binding, _generic=True)
            self.assertEqual(refused.exception.code, "project_unknown_workspace")
            held = await self.continue_room(unreadable, "Use the blue drawing.")
            self.assertEqual([(event["text"], event["held_reason"]) for event in held["events"]
                              if event["kind"] == "message" and event.get("held")],
                             [("Use the blue drawing.", "project_unknown_workspace")])
            self.assertEqual(len(self.calls("claude", "work", "T1")), 1, "nothing was sent to a partner")
        finally:
            away.rename(folder)
            self.service._projects.pop(room_id, None)
        back = await self.service.read_room(room_id)
        self.assertEqual((back["project"]["available"], back["continuation"]["can_send"]), (True, True))
        self.there_now = True
        await self.continue_room(back)
        await self.settle()
        again = self.calls("claude", "work", "T1")
        self.assertEqual(len(again), 2, "the same room continues once the folder is back")
        self.assertIn("Use the blue drawing.", str(again[1]["context"]), "what the user wrote meanwhile reaches the partner")
