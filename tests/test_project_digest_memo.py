"""A large folder's snapshot digest is not re-encoded on every room read."""
import hashlib
import random
import unittest
from unittest.mock import patch
from uuid import uuid4

from local_agent_coordinator import folder_workspace, room_service
from local_agent_coordinator.project_workspace import project_digest
import test_folder_workspace as folders


def folder(count, *, text="VALUE = 1\n", extra=None):
    files = [{"path": f"pkg/m{number}.py", "sha256": hashlib.sha256((text + str(number)).encode()).hexdigest(),
              "owner": "codex", "bytes": len(text) + len(str(number)), "content": text + str(number)}
             for number in range(count)]
    return {"format": 1, "kind": "folder", "revision": 3, "files": files, "source": {"path": "/fictional"},
            "total_files": count, "total_bytes": 10, "excluded": [], "root_entries": [], "root_entries_truncated": False,
            **(extra or {})}


class ProjectDigestMemoTests(unittest.TestCase):
    def setUp(self):
        room_service._PROJECT_DIGESTS.clear()
        folder_workspace._DISPLAY_DIGESTS.clear()
        self.addCleanup(folder_workspace._DISPLAY_DIGESTS.clear)

    def test_a_large_folder_is_digested_in_full_once_per_state(self):
        # Catches: one 继续 in a large project encoding all its text nine
        # times (about 1.5 s each) on the shared loop before the message sent.
        snapshot = folder(80)
        expected = project_digest(snapshot)
        full = []
        real = folder_workspace.snapshot_digest
        def counted(value):
            self.assertTrue(all("content" in item for item in value["files"]))
            full.append(1)
            return real(value)
        with patch.object(folder_workspace, "snapshot_digest", counted), \
                patch.object(room_service, "project_digest", side_effect=AssertionError("whole text as one string")):
            self.assertEqual(room_service._project_digest(snapshot), expected)
            self.assertEqual(room_service._project_digest(folder(80)), expected)
        self.assertEqual(len(full), 1)

    def test_a_snapshot_digested_one_file_at_a_time_is_project_digest_exactly(self):
        # Catches: the streamed encoding differing from project_digest's JSON in
        # any byte (escapes, separators, key order, the keys around "files"),
        # which would refuse every action bound to what the window showed.
        alphabet = [chr(code) for code in range(0x00, 0x100)] + list('中文"\\/') + ["\u2028", "\ud7ff", "\ue000", "😀", "\U0010ffff"]
        generator = random.Random(20261229)
        cases = [folder(0), folder(1), folder(3, text="中文 😀 \"q\"\\\x00\x1f\x7f\x80\xff\t\n\r\x08\x0c"),
                 folder(70, extra={"deleted_files": [{"path": "gone.txt", "sha256": "0" * 64, "owner": None}],
                                   "excluded": {"secrets": 2, "ignored": 1}, "zzz_after_files": [1, None, True]})]
        binary = folder(2)
        binary["files"].append({"path": "b.bin", "sha256": "1" * 64, "owner": None, "bytes": 3, "content": None, "text": False})
        cases.append(binary)
        for _ in range(60):
            text = "".join(generator.choice(alphabet) for _ in range(generator.randrange(0, 300)))
            cases.append(folder(generator.randrange(1, 5), text=text))
        for snapshot in cases:
            self.assertEqual(folder_workspace.snapshot_digest(snapshot), project_digest(snapshot))

    def test_an_action_takes_the_exact_digest_a_display_read_computed(self):
        # Catches: an action encoding a large folder's whole text again (7 s and
        # gigabytes, 2026-12-29) right after a display read of the same state
        # computed its exact digest; and that digest differing from the action's.
        case = folders.FolderWorkspaceTests("seed")
        case.setUp()
        self.addCleanup(case.temporary.cleanup)
        for number in range(70):
            (case.source / f"f{number:03}.txt").write_text(f"text {number}\n中文\n")
        case.seed()
        revision = case.workspace.snapshot()["revision"]
        case.workspace.apply("codex", str(uuid4()), revision, [case.proposal(f"f{number:03}.txt", f"changed {number}\n")
                                                              for number in range(66)])
        _, shown = case.workspace.display_snapshot()
        full = case.workspace.snapshot()
        self.assertEqual(shown, project_digest(full))
        with patch.object(folder_workspace, "snapshot_digest", side_effect=AssertionError("encoded the text again")):
            self.assertEqual(room_service._project_digest(full), shown)

    def test_any_change_of_state_is_a_different_digest(self):
        # Catches: the memo answering for another state: a changed file, a
        # new revision, or a file that is no longer there.
        base = room_service._project_digest(folder(80))
        changed = folder(80)
        changed["files"][7]["content"] = "VALUE = 2\n7"
        changed["files"][7]["sha256"] = hashlib.sha256(b"VALUE = 2\n7").hexdigest()
        for other in (changed, folder(80, extra={"revision": 4}), folder(79)):
            self.assertEqual(room_service._project_digest(other), project_digest(other))
            self.assertNotEqual(room_service._project_digest(other), base)

    def test_small_and_non_folder_snapshots_are_digested_directly(self):
        # Catches: the memo applied where content is not bound to a SHA-256.
        for snapshot in (folder(3), {**folder(80), "kind": "python"}):
            self.assertEqual(room_service._project_digest(snapshot), project_digest(snapshot))
        self.assertEqual(room_service._PROJECT_DIGESTS, {})


if __name__ == "__main__":
    unittest.main()
