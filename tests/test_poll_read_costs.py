"""What a 3 s UI poll and the 2 s watchdog re-read in a long room.

On 2026-12-03 the 九烛 room (139k events, 6462 project files) kept the one
service loop busy: each room-state poll decoded the whole project index 24
times, the room list 29 times, and every watchdog tick re-decoded all claim and
cleanup events. These tests pin the cheaper reads to the same results.
"""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from local_agent_coordinator import room_store
from local_agent_coordinator.folder_workspace import FolderWorkspace
from local_agent_coordinator.project_catalog import ProjectCatalog
from local_agent_coordinator.project_workspace import ProjectWorkspaceError
from local_agent_coordinator.room_service import RoomService, _metadata_in_batches


class _Index:
    """metadata_for_paths over a fixed index order, counting whole-index reads."""

    def __init__(self, order):
        self.order, self.reads = order, 0

    def metadata_for_paths(self, paths):
        self.reads += 1
        selected = set(paths)
        return [{"path": path, "sha256": path[::-1]} for path in self.order if path in selected]


class MetadataBatchTests(unittest.TestCase):
    def test_one_index_read_returns_what_the_16_path_batches_returned(self):
        # Catches a single read reordering files: the index is not sorted like
        # the request, so global index order differs from per-batch order.
        paths = [f"src/file_{index:02d}.gd" for index in range(40)]
        project = _Index(list(reversed(paths)) + ["src/not_requested.gd"])
        batched = [file for offset in range(0, len(paths), 16)
                   for file in project.metadata_for_paths(paths[offset:offset + 16])]
        project.reads = 0
        self.assertEqual(_metadata_in_batches(project, paths), batched)
        self.assertEqual(project.reads, 1)
        self.assertEqual(_metadata_in_batches(project, []), [])
        self.assertEqual(project.reads, 1, "no paths reads no index")

    def test_paths_it_cannot_place_fall_back_to_the_batches(self):
        project = _Index(["a", "b"])
        project.metadata_for_paths = lambda paths, _read=project.metadata_for_paths: [
            {**file, "path": "./" + file["path"]} for file in _read(paths)]
        self.assertEqual(_metadata_in_batches(project, ["a", "b"]), [
            {"path": "./a", "sha256": "a"}, {"path": "./b", "sha256": "b"}])


class KindEventCacheTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = room_store.RoomStore(Path(directory.name) / "rooms.sqlite3")
        self.room, _ = self.store.create_room("Fictional room", "claude", str(uuid4()))
        self.kinds = ("job_claimed", "job_cleanup")

    def event(self, kind, **fields):
        with self.store._connection(write=True) as db:
            self.store._event(db, self.room, kind, sender="claude", **fields)

    def test_later_reads_decode_only_new_events_and_see_rewrites(self):
        # Catches the watchdog re-decoding every claim and cleanup event of a
        # long room on each 2 s tick, and a cache that misses appends or edits.
        for index in range(30):
            self.event("job_claimed", job_id=f"job-{index}")
            self.event("message", recipient="all", text=f"Fictional message {index}.")
        first = self.store.events_of_kinds(self.room, self.kinds)
        self.assertEqual([event["job_id"] for event in first], [f"job-{index}" for index in range(30)])
        self.event("job_cleanup", job_id="job-3", cleanup_confirmed=True)
        decoded = []
        loads = json.loads

        def counted(text, *args, **kwargs):
            decoded.append(text)
            return loads(text, *args, **kwargs)

        with patch.object(room_store.json, "loads", side_effect=counted):
            second = self.store.events_of_kinds(self.room, self.kinds)
        self.assertEqual(len(decoded), 1, "only the new cleanup event is decoded")
        self.assertEqual(second[:-1], first)
        self.assertEqual((second[-1]["kind"], second[-1]["cleanup_confirmed"]), ("job_cleanup", True))
        second[0]["job_id"] = "mutated by a caller"
        self.assertEqual(self.store.events_of_kinds(self.room, self.kinds)[0]["job_id"], "job-0")
        with self.store._connection(write=True) as db:
            db.execute("UPDATE events SET value_json=json_set(value_json,'$.cleanup_confirmed',json('false')) "
                       "WHERE seq=?", (second[-1]["seq"],))
        self.assertIs(self.store.events_of_kinds(self.room, self.kinds)[-1]["cleanup_confirmed"], False)
        self.assertEqual(self.store.events_of_kinds(self.room, ("job_cleanup",))[0]["job_id"], "job-3")


class ProjectLookupTests(unittest.IsolatedAsyncioTestCase):
    async def test_opening_a_project_never_reads_the_room_timeline(self):
        # Catches _project() decoding and caching a long room's whole timeline
        # just to learn its mode, which the room list then kept in memory.
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()

        async def never(*args, **kwargs):
            raise AssertionError("no model call")

        service = RoomService(root / "rooms.sqlite3", root / "workspaces", invoke=never, native_invoke=never)
        self.addAsyncCleanup(service.shutdown)
        room, _ = service.store.create_room("Fictional room", "claude", str(uuid4()))
        service.store._timelines.clear()
        with patch.object(service.store, "snapshot", wraps=service.store.snapshot) as snapshot:
            with self.assertRaises(ProjectWorkspaceError):
                service._project(room)  # This fictional room has no stored project; the lookup still ran.
        self.assertTrue(snapshot.call_args_list)
        self.assertTrue(all(call.kwargs.get("events") is False for call in snapshot.call_args_list))
        self.assertNotIn(room, service.store._timelines)


class FolderIndexTests(unittest.TestCase):
    def test_a_validated_index_is_still_reread_and_hash_checked(self):
        # Catches the fast decode of validated bytes skipping the integrity
        # check: changed bytes on disk must still be refused.
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name).resolve()
        (base / "source").mkdir()
        (base / "source" / "notes.md").write_text("Fictional notes.\n", encoding="utf-8")
        registration = ProjectCatalog(base / "catalog").register_folder("示例项目", str(base / "source"))
        workspace = FolderWorkspace(base / "private", str(uuid4()), create=True)
        workspace.seed_folder(registration)
        first = workspace.metadata_for_paths(["notes.md"])
        slow = []
        decode = workspace._decode_json

        def watched(raw):
            if b'"files"' in raw:
                slow.append(raw)
            return decode(raw)

        with patch.object(workspace, "_decode_json", side_effect=watched):
            self.assertEqual(workspace.metadata_for_paths(["notes.md"]), first)
        self.assertEqual(slow, [], "validated index bytes use the fast decoder")
        index = next(path for path in (base / "private").rglob("*.json")
                     if path.parent.name == "revisions" and b"notes.md" in path.read_bytes())
        index.chmod(0o600)
        index.write_bytes(index.read_bytes().replace(b"notes.md", b"notez.md"))
        with self.assertRaises(Exception) as caught:
            workspace.metadata_for_paths(["notes.md"])
        self.assertEqual(getattr(caught.exception, "code", None), "project_storage_corrupt")


if __name__ == "__main__":
    unittest.main()
