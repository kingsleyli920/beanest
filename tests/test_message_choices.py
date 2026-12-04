"""A partner's optional question carries its options as data; a malformed block stays an ordinary message.

Every expected value below is a hand-written literal. No real model is invoked.
"""
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from local_agent_coordinator.message_choices import message_choices
from local_agent_coordinator.room_store import RoomStore


QUESTION = ("第 9 日已有冷读，原定窗口无法证明连续稳定。是否同意改用第 22 日阶段验收？"
            "未获同意前继续按原规则运行。\n")
VALID = QUESTION + "```choices\n同意第 22 日阶段验收\n继续原 30 日验收\n```"


class ParseTests(unittest.TestCase):
    def test_valid_block_gives_numbered_options(self):
        # Catches: options not read from a well-formed trailing block, or ids not stable.
        self.assertEqual(message_choices(VALID), [{"id": "c1", "label": "同意第 22 日阶段验收"},
                                                  {"id": "c2", "label": "继续原 30 日验收"}])

    def test_list_markers_blank_lines_and_trailing_space_are_tolerated(self):
        # Catches: a partner keeping its list habit inside the block losing the buttons.
        text = "Which window next?\n```choices\n- Shorter window\n\n2. Original window\n* Both, one after another\n```  \n\n"
        self.assertEqual([choice["label"] for choice in message_choices(text)],
                         ["Shorter window", "Original window", "Both, one after another"])

    def test_malformed_blocks_are_not_choices(self):
        # Catches: the backend accepting a shape the interface would have to guess at.
        cases = {
            "one option": "Pick?\n```choices\nOnly one\n```",
            "five options": "Pick?\n```choices\nA\nB\nC\nD\nE\n```",
            "duplicate": "Pick?\n```choices\nSame\nSame\n```",
            "too long": "Pick?\n```choices\nShort\n" + "x" * 81 + "\n```",
            "no question": "```choices\nA\nB\n```",
            "not at the end": "Pick?\n```choices\nA\nB\n```\nI will keep going.",
            "unclosed": "Pick?\n```choices\nA\nB\n",
            "plain list": "Pick?\n- A\n- B",
            "other fence": "Pick?\n```text\nA\nB\n```",
            "fence in label": "Pick?\n```choices\nA ``` B\nC\n```",
            "control character": "Pick?\n```choices\nA\tB\nC\n```",
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.assertIsNone(message_choices(text))
        self.assertIsNone(message_choices(None))

    def test_label_at_the_limit_is_kept(self):
        # Catches: an off-by-one that rejects an 80-character option.
        text = "Pick?\n```choices\n" + "y" * 80 + "\nShort\n```"
        self.assertEqual(len(message_choices(text)[0]["label"]), 80)

    def test_only_the_last_block_counts(self):
        # Catches: an earlier block in the prose swallowing the real one, or both being merged.
        text = "Earlier note:\n```choices\nOld A\nOld B\n```\nNow pick:\n```choices\nNew A\nNew B\n```"
        self.assertEqual([choice["label"] for choice in message_choices(text)], ["New A", "New B"])


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = RoomStore(Path(self.directory.name) / "rooms.sqlite3", clock=lambda: 1000.0,
                               agent_adapters={"claude": "claude", "codex": "codex"})
        self.room = self.store.create_room("Goal", "codex", str(uuid4()))[0]

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def finish(self, message, state="done"):
        job = self.store.claim(self.room, "codex")
        self.store.finish_job(job["id"], message=message, state=state)
        return [event for event in self.store.snapshot(self.room)["events"]
                if event["kind"] == "message" and event["sender"] == "codex"][-1]

    def test_partner_reply_with_choices_keeps_its_text_and_records_options(self):
        # Catches: the options not reaching the event, or the original words being rewritten.
        event = self.finish(VALID)
        self.assertEqual(event["text"], VALID)
        self.assertIs(event["non_blocking"], True)
        self.assertEqual(event["choices"], [{"id": "c1", "label": "同意第 22 日阶段验收"},
                                            {"id": "c2", "label": "继续原 30 日验收"}])

    def test_malformed_block_falls_back_to_the_full_ordinary_message(self):
        # Catches: a bad block dropping content or still producing buttons.
        text = QUESTION + "```choices\n只有一个选项\n```"
        event = self.finish(text)
        self.assertEqual(event["text"], text)
        self.assertNotIn("choices", event)
        self.assertNotIn("non_blocking", event)

    def test_needs_user_reply_keeps_the_blocking_path(self):
        # Catches: a waiting partner's question turning into a non-blocking button card.
        event = self.finish(VALID, state="needs_user")
        self.assertEqual(event["text"], VALID)
        self.assertNotIn("choices", event)

    def test_user_message_with_a_block_is_never_a_question(self):
        # Catches: the user's own words being parsed as a partner offering options.
        self.store.send_message(self.room, VALID, "codex", str(uuid4()))
        event = [event for event in self.store.snapshot(self.room)["events"] if event["kind"] == "message"][-1]
        self.assertEqual(event["sender"], "user")
        self.assertNotIn("choices", event)


if __name__ == "__main__":
    unittest.main()
