"""Metadata polling keeps exact bindings without reloading project text."""
import os
import threading
import json
from unittest.mock import patch
import unittest
from uuid import uuid4

from local_agent_coordinator.project_workspace import ProjectWorkspaceError, project_digest
import test_folder_workspace as folders
import test_room_paging as paging


class FolderDisplaySnapshotTests(unittest.TestCase):
    setUp = folders.FolderWorkspaceTests.setUp
    seed = folders.FolderWorkspaceTests.seed
    assertCode = folders.FolderWorkspaceTests.assertCode

    def edit(self, content):
        current = self.workspace.snapshot()
        prior = self.workspace.metadata_for_paths(["report.txt"])
        return self.workspace.apply("codex", str(uuid4()), current["revision"], [{"path": "report.txt",
            "previous_sha256": prior[0]["sha256"] if prior else None, "content": content}])

    def test_exact_digest_unicode_controls_binary_empty_and_deleted_metadata(self):
        empty, digest = self.workspace.display_snapshot()
        self.assertEqual(digest, project_digest(self.workspace.snapshot()))
        self.assertEqual(empty["files"], [])
        for number in range(105):
            (self.source / f"{number}.txt").write_text("baseline")
        self.seed()
        self.edit('中文 😀 "quoted"\\slash\tline\n\r')
        current = self.workspace.snapshot()
        prior = self.workspace.metadata_for_paths(["1.txt"])[0]
        self.workspace.apply("codex", str(uuid4()), current["revision"], [
            {"path": "binary.bin", "previous_sha256": None, "content_base64": "AP8A"},
            {"path": "empty.txt", "previous_sha256": None, "content": ""},
            {"path": "1.txt", "previous_sha256": prior["sha256"], "deleted": True}], native=True)
        full = self.workspace.snapshot()
        metadata, digest = self.workspace.display_snapshot()
        self.assertEqual(digest, project_digest(full))
        expected = [{**{key: value for key, value in file.items() if key != "content"},
                     "content_available": isinstance(file.get("content"), str)} for file in full["files"]]
        self.assertEqual(metadata, {**full, "files": expected})
        self.assertTrue(metadata["root_entries_truncated"])
        with patch.object(self.workspace, "_raw", side_effect=AssertionError("Warm display reloaded text")):
            self.assertEqual(self.workspace.display_snapshot(), (metadata, digest))

    def test_display_and_path_metadata_use_shared_read_locks(self):
        self.seed()
        with patch.object(self.workspace, "_locked", wraps=self.workspace._locked) as locked:
            self.workspace.display_snapshot()
            self.workspace.metadata_for_paths(["report.txt"])
        self.assertEqual([call.kwargs for call in locked.call_args_list], [{"shared": True}, {"shared": True}])

    def test_new_revision_and_owner_metadata_recompute_exact_binding(self):
        self.seed()
        self.edit("one")
        _, old_digest = self.workspace.display_snapshot()
        self.edit("two")
        metadata, digest = self.workspace.display_snapshot()
        self.assertNotEqual(old_digest, digest)
        self.assertEqual(digest, project_digest(self.workspace.snapshot()))
        self.assertEqual(metadata["files"][0]["owner"], "codex")
        entry = metadata["files"][0]
        self.workspace.apply("claude", str(uuid4()), metadata["revision"], [{"path": "report.txt",
            "previous_sha256": entry["sha256"], "content": "two"}], ownership_grants={"report.txt": {
                "old_owner": "codex", "new_owner": "claude", "sha256": entry["sha256"]}})
        transferred, transferred_digest = self.workspace.display_snapshot()
        self.assertEqual(transferred["files"][0]["owner"], "claude")
        self.assertNotEqual(transferred_digest, digest)
        self.assertEqual(transferred_digest, project_digest(self.workspace.snapshot()))

    def test_corrupt_index_does_not_reuse_a_previously_valid_display_digest(self):
        self.seed()
        self.edit("exact bytes")
        self.workspace.display_snapshot()
        room = self.root / self.room_id
        manifest = json.loads((room / "manifest.json").read_text())
        index = room / "revisions" / (manifest["commits"][-1]["snapshot_id"] + ".json")
        index.write_text("{}")
        with self.assertRaises(ProjectWorkspaceError):
            self.workspace.display_snapshot()
        with self.assertRaises(ProjectWorkspaceError):
            self.workspace.snapshot()

    def test_blob_corruption_symlink_and_cold_concurrent_change_never_reuse_cached_digest(self):
        self.seed()
        self.edit("valid text")
        self.workspace.display_snapshot()
        entry = self.workspace.snapshot()["files"][0]
        blob = self.root / self.room_id / "blobs" / entry["sha256"]
        blob.write_text("wrong text")  # Same byte count, distinct stat/hash.
        with self.assertRaises(ProjectWorkspaceError):
            self.workspace.display_snapshot()
        with self.assertRaises(ProjectWorkspaceError):
            self.workspace.snapshot()  # Actions keep their independent fresh verification.
        blob.write_text("valid text")
        blob.unlink()
        outside = self.base / "outside"
        outside.write_text("valid text")
        blob.symlink_to(outside)
        with self.assertRaises(ProjectWorkspaceError):
            self.workspace.display_snapshot()
        blob.unlink()
        blob.write_text("valid text")
        os.chmod(blob, 0o600)
        self.workspace._display_digest_cache = None
        compute = self.workspace._display_digest
        def changed_during_digest(*args):
            result = compute(*args)
            blob.write_text("other text")
            return result
        with patch.object(self.workspace, "_display_digest", side_effect=changed_during_digest):
            with self.assertRaises(ProjectWorkspaceError):
                self.workspace.display_snapshot()
        self.assertIsNone(self.workspace._display_digest_cache)

    def many_changed(self, count):
        for number in range(count):
            (self.source / f"f{number:03}.txt").write_text(f"baseline {number}\n")
        self.seed()
        revision = self.workspace.snapshot()["revision"]
        self.workspace.apply("codex", str(uuid4()), revision, [
            {"path": f"f{number:03}.txt", "previous_sha256": entry["sha256"], "content": f"版本一 {number} \"q\"\\\n"}
            for number, entry in enumerate(self.workspace.metadata_for_paths([f"f{n:03}.txt" for n in range(count)]))])

    def change(self, *paths, content="版本二\n"):
        revision = self.workspace.snapshot()["revision"]
        prior = {entry["path"]: entry["sha256"] for entry in self.workspace.metadata_for_paths(list(paths))}
        self.workspace.apply("codex", str(uuid4()), revision, [
            {"path": path, "previous_sha256": prior.get(path), "content": content} for path in paths])

    def read_counting(self):
        read = []
        real = self.workspace._readable
        def counted(blobs, entry):
            read.append(entry["path"])
            return real(blobs, entry)
        with patch.object(self.workspace, "_readable", side_effect=counted):
            _, digest = self.workspace.display_snapshot()
        self.assertEqual(digest, project_digest(self.workspace.snapshot()))
        return read

    def test_a_new_revision_hashes_again_only_from_its_first_changed_file(self):
        # Catches: every new revision of a long room reading and encoding all
        # of its changed text again for the window (2 GB, 9-34 s per state
        # read, 2026-12-29), and a resumed digest that is not project_digest.
        self.many_changed(300)
        self.assertEqual(len(self.read_counting()), 300)
        # The last file the first kept state hashed: that state must not be resumed from.
        boundary = self.workspace._display_states[2][0][0] - 1
        self.change(f"f{boundary:03}.txt")
        self.assertIn(f"f{boundary:03}.txt", self.read_counting())
        self.change("f299.txt")
        late = self.read_counting()
        self.assertIn("f299.txt", late)
        self.assertLessEqual(len(late), 129)
        self.change("f150.txt", "f298.txt", "zz-new.txt")
        middle = self.read_counting()
        self.assertIn("f150.txt", middle)
        self.assertNotIn("f000.txt", middle)
        self.assertLessEqual(len(middle), 151 + 128)
        self.change("f000.txt")
        self.assertEqual(len(self.read_counting()), 301)

    def test_a_resumed_digest_reads_again_a_blob_whose_identity_changed(self):
        # Catches: resuming past a file whose stored blob is no longer the one
        # verified, so a corrupt early blob is never read again.
        self.many_changed(300)
        self.read_counting()
        early = self.workspace.metadata_for_paths(["f010.txt"])[0]
        blob = self.root / self.room_id / "blobs" / early["sha256"]
        info = blob.stat()
        os.utime(blob, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
        self.change("f299.txt")
        self.assertIn("f010.txt", self.read_counting())
        self.change("f298.txt")
        corrupt = blob.read_text().replace("版本一", "版本二")
        self.assertEqual(len(corrupt.encode()), early["bytes"])
        blob.write_text(corrupt)   # same size, other text
        self.assertCode("project_storage_corrupt", self.workspace.display_snapshot)

    def test_a_warm_display_read_opens_no_blob_and_still_refuses_an_unsafe_one(self):
        # Catches: every poll opening each changed text blob to read its
        # identity (11,000 opens a read in a long room), and the identity
        # check no longer refusing a blob _blob would refuse.
        self.many_changed(5)
        self.workspace.display_snapshot()
        with patch.object(self.workspace, "_blob", side_effect=AssertionError("a warm read opened a blob")):
            self.workspace.display_snapshot()
        entry = self.workspace.metadata_for_paths(["f002.txt"])[0]
        blob = self.root / self.room_id / "blobs" / entry["sha256"]
        os.chmod(blob, 0o644)
        self.assertCode("project_unsafe_path", self.workspace.display_snapshot)
        os.chmod(blob, 0o600)
        os.link(blob, self.base / "second-name")
        self.assertCode("project_unsafe_path", self.workspace.display_snapshot)
        os.unlink(self.base / "second-name")
        blob.write_text(blob.read_text() + "longer")
        os.chmod(blob, 0o600)
        self.assertCode("project_storage_corrupt", self.workspace.display_snapshot)

    def test_reads_share_the_lock_and_only_a_write_waits_for_them(self):
        # Catches: a read-only operation taking the project lock exclusively,
        # so a display read waits behind an action's full read or a partner
        # call's export of the whole project (21.8 s on a 9.6 GB copy, 2026-12-29),
        # and a write that no longer waits for a read.
        self.many_changed(3)
        path = "f001.txt"
        with patch.object(self.workspace, "_locked", wraps=self.workspace._locked) as locked:
            revision = self.workspace.snapshot()["revision"]
            self.workspace.index_sha256(revision)
            self.workspace.metadata_with_digest()
            self.workspace.metadata_with_digest(revision - 1)
            self.workspace.metadata_snapshot()
            self.workspace.files_for_paths([path])
            self.workspace.raw_files_for_paths([path])
            with self.workspace.verified_file(path):
                pass
            with self.workspace.stored_versions():
                pass
            self.workspace.materialize_snapshot(self.base / "export")
            for kind, query in (("list", None), ("read", None), ("search", "版本")):
                self.workspace.inspect({"kind": kind, "path": path if kind == "read" else "", "query": query,
                                        "offset": 0, "limit": 10})
            self.workspace.source_comparison(path)
            self.workspace.display_snapshot()
            self.workspace.metadata_for_paths([path])
        self.assertTrue(locked.call_args_list)
        self.assertEqual([call.kwargs for call in locked.call_args_list], [{"shared": True}] * len(locked.call_args_list))
        shown, written = threading.Event(), threading.Event()
        with self.workspace.verified_file(path):
            threading.Thread(target=lambda: (self.workspace.display_snapshot(), shown.set()), daemon=True).start()
            self.assertTrue(shown.wait(10), "a display read waited for another read")
            writer = threading.Thread(target=lambda: (self.change(path), written.set()), daemon=True)
            writer.start()
            self.assertFalse(written.wait(0.5), "a write did not wait for a read")
        self.assertTrue(written.wait(10))
        writer.join()


class FolderDisplayHTTPTests(unittest.TestCase):
    setUp = paging.RoomPagingHTTPTests.setUp
    tearDown = paging.RoomPagingHTTPTests.tearDown
    request = paging.RoomPagingHTTPTests.request

    def large_project(self):
        source = self.root / "source"
        source.mkdir()
        registration = self.service.catalog.register_folder("Synthetic source", str(source))
        room_id, _ = self.service.store.create_room("Inspect a large report.", "claude", str(uuid4()),
            mode="project_folder", project_id=registration["id"], work_mode="build")
        project = self.service._project(room_id, create=True)
        seeded = project.seed_folder(registration)
        content = "Large report 中文\\n" * (256 * 1024)
        project.apply("claude", "large-report", seeded["revision"], [{"path": "report.txt", "previous_sha256": None, "content": content}])
        return room_id, project, content

    def test_state_poll_does_not_load_large_file_but_full_read_and_binding_remain_exact(self):
        room_id, project, content = self.large_project()
        full = project.snapshot()
        expected_digest = project_digest(full)
        code, cold, size = self.request("GET", f"/api/rooms/{room_id}/state")
        self.assertEqual(code, 200, cold)
        self.assertEqual(cold["project"]["snapshot_sha256"], expected_digest)
        self.assertTrue(cold["project"]["files"][0]["content_available"])
        self.assertNotIn("content", cold["project"]["files"][0])
        self.assertLess(size, 64 * 1024)
        with patch.object(project, "_raw", side_effect=AssertionError("Polling loaded full content")):
            for _ in range(3):
                code, state, _ = self.request("GET", f"/api/rooms/{room_id}/state")
                self.assertEqual(code, 200, state)
                self.assertEqual(state, cold)
        code, raw, _ = self.request("GET", f"/api/rooms/{room_id}")
        self.assertEqual(code, 200, raw)
        self.assertEqual(raw["project"]["files"][0]["content"], content)
        self.assertEqual(raw["project"]["snapshot_sha256"], expected_digest)
        self.assertEqual(self.calls, [])

    def test_cold_code_status_uses_only_fresh_metadata_while_binding_keeps_full_read(self):
        room_id, project, _ = self.large_project()
        original = self.service._code_status_context(room_id)
        with patch.object(project, "_raw", side_effect=AssertionError("Code status loaded project content")):
            metadata = self.service._code_status_context(room_id, metadata_only=True)
            self.assertEqual(metadata["canonical"], original["canonical"])
            self.assertEqual(metadata["workspaces"], original["workspaces"])
            for path, entry in original["canonical_changes"].items():
                self.assertEqual({key: value for key, value in entry.items() if key != "content"},
                                 {key: value for key, value in metadata["canonical_changes"][path].items()
                                  if key != "content_available"})
            code, status, _ = self.request("GET", f"/api/rooms/{room_id}/code-status")
            self.assertEqual(code, 200, status)
            self.assertEqual(status["workspaces"][0]["path"], str(self.root / "source"))
            # Binding still takes the fresh full read; this synthetic guard must
            # fail it rather than let the read-only optimization bypass it.
            code, failure, _ = self.request("POST", f"/api/rooms/{room_id}/delivery-repository", {"workspace_id": "project"})
            self.assertEqual((code, failure.get("error")), (500, "operation_failed"))
        self.assertIsNone(self.service.store.delivery_repository(room_id))
        self.assertEqual(self.calls, [])
