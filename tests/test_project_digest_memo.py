"""A large folder's snapshot digest is not re-encoded on every room read."""
import hashlib
import unittest
from unittest.mock import patch

from local_agent_coordinator import room_service
from local_agent_coordinator.project_workspace import project_digest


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

    def test_a_large_folder_is_digested_in_full_once_per_state(self):
        # Catches: one 继续 in a large project encoding all its text nine
        # times (about 1.5 s each) on the shared loop before the message sent.
        snapshot = folder(80)
        expected = project_digest(snapshot)
        full = []
        real = room_service.project_digest
        def counted(value):
            if any("content" in item for item in value["files"]):
                full.append(1)
            return real(value)
        with patch.object(room_service, "project_digest", counted):
            self.assertEqual(room_service._project_digest(snapshot), expected)
            self.assertEqual(room_service._project_digest(folder(80)), expected)
        self.assertEqual(len(full), 1)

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
