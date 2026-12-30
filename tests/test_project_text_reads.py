"""What reads a large folder's whole text, and what must not.

An action, a call that ends, the next call's prompt and binding, and every
recovery audit need a folder project's metadata and the exact digest of its
full snapshot, never every changed file's text at once: in a long room that
was 2 GB of text read as 3.6 GB of strings, several times for each call that
ended (2026-12-29, the service swinging between 3 and 9 GB).
"""
import base64
import os
import random
import traceback
from unittest.mock import patch
import unittest
from uuid import uuid4

from local_agent_coordinator import folder_workspace
from local_agent_coordinator.folder_workspace import FolderWorkspace
from local_agent_coordinator.project_workspace import project_digest
import test_folder_service as folder_service
import test_folder_workspace as folders
import test_native_room_service as native

ALPHABET = ([chr(code) for code in range(0x20, 0x100)] + list('中文"\\/') +
            ["\u2028", "\ud7ff", "\ue000", "😀", "\U0010ffff", "\t", "\n", "\r"])


WHOLE_READS = []
SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10" fill="green"/></svg>'


def no_whole_text(self, index, blobs, *, include_content=True):
    if include_content and any(item["changed"] and item["text"] for item in index["files"]):
        WHOLE_READS.append(" <- ".join(f"{frame.name}:{frame.lineno}" for frame in traceback.extract_stack()[-6:-1]))
        raise AssertionError("read every changed file's text at once")
    return REAL_SUMMARY(self, index, blobs, include_content=False)


REAL_SUMMARY = FolderWorkspace._summary


class MetadataWithDigestTests(unittest.TestCase):
    setUp = folders.FolderWorkspaceTests.setUp
    seed = folders.FolderWorkspaceTests.seed
    proposal = folders.FolderWorkspaceTests.proposal
    assertCode = folders.FolderWorkspaceTests.assertCode
    inspect = folders.FolderWorkspaceTests.inspect

    def forget(self):
        """What a restarted service knows: no digest and no verified blob."""
        folder_workspace._DISPLAY_DIGESTS.clear()
        folder_workspace._VERIFIED_BLOBS.clear()
        self.workspace._display_digest_cache = self.workspace._display_states = None

    def history(self):
        """Revisions with Unicode, escapes, a binary file, an empty file, a
        deletion and files larger than one streamed piece; returns them all."""
        self.addCleanup(self.forget)
        self.forget()
        for number in range(70):
            (self.source / f"f{number:03}.txt").write_text(f"baseline {number}\n")
        seeded = self.seed()["revision"]
        generator = random.Random(20261229)
        texts = ["".join(generator.choice(ALPHABET) for _ in range(generator.randrange(0, 400))) for _ in range(66)]
        first = self.workspace.apply("codex", str(uuid4()), seeded,
                                     [self.proposal(f"f{number:03}.txt", text) for number, text in enumerate(texts)])["revision"]
        prior = self.workspace.metadata_for_paths(["f067.txt"])[0]
        second = self.workspace.apply("claude", str(uuid4()), first, [
            {"path": "b.bin", "previous_sha256": None, "content_base64": "AP8A"},
            {"path": "empty.txt", "previous_sha256": None, "content": ""},
            {"path": "f067.txt", "previous_sha256": prior["sha256"], "deleted": True},
            {"path": "big.txt", "previous_sha256": None, "content": "中文😀\"\\\n" * 40 + "tail"}], native=True)["revision"]
        return [seeded, first, second]

    def test_metadata_and_digest_are_metadata_snapshot_and_the_full_snapshots_digest_exactly(self):
        # Catches: an action's binding differing in any byte from project_digest
        # of the full snapshot it used to read (escapes, a multi-byte character
        # split between two streamed pieces, binary, deleted and empty files, an
        # older revision resumed from the newest one's hash states), which would
        # refuse every action bound to what an earlier service computed.
        revisions = self.history()
        expected = {revision: (self.workspace.metadata_snapshot(revision), project_digest(self.workspace.snapshot(revision)))
                    for revision in revisions}
        for piece in (1, 2, 3, 5, 7, 1 << 20):
            with patch.object(folder_workspace, "_STREAM_BYTES", piece):
                for order in (revisions, list(reversed(revisions))):
                    self.forget()
                    for revision in order:
                        self.assertEqual(self.workspace.metadata_with_digest(revision), expected[revision], (piece, revision))
                    self.assertEqual(self.workspace.metadata_with_digest(), expected[revisions[-1]])
                    self.assertEqual(self.workspace.display_snapshot(), expected[revisions[-1]])

    def test_no_read_holds_every_changed_files_text(self):
        # Catches: metadata_with_digest falling back to snapshot() (every
        # changed file's text held at once), and a warm read opening blobs.
        revisions = self.history()
        expected = project_digest(self.workspace.snapshot(revisions[1]))
        self.forget()
        with patch.object(FolderWorkspace, "_summary", no_whole_text), patch.object(folder_workspace, "_STREAM_BYTES", 8):
            self.assertEqual(self.workspace.metadata_with_digest(revisions[1])[1], expected)
            self.workspace.metadata_with_digest()
            with patch.object(self.workspace, "_blob", side_effect=AssertionError("a warm read opened a blob")):
                self.assertEqual(self.workspace.metadata_with_digest(revisions[1])[1], expected)
                self.workspace.metadata_with_digest()

    def test_a_digest_known_from_before_still_verifies_each_blob_once(self):
        # Catches: a remembered digest standing for blobs never read since the
        # service started, or for a blob whose bytes changed after it was read
        # (same size, so only its identity and SHA-256 tell).
        revisions = self.history()
        _, digest = self.workspace.metadata_with_digest(revisions[1])
        folder_workspace._VERIFIED_BLOBS.clear()
        opened = []
        real = self.workspace._verified_blob
        with patch.object(self.workspace, "_verified_blob", side_effect=lambda blobs, entry: opened.append(entry["path"]) or real(blobs, entry)):
            self.assertEqual(self.workspace.metadata_with_digest(revisions[1])[1], digest)
            self.assertEqual(self.workspace.metadata_with_digest(revisions[1])[1], digest)
        changed = self.workspace.metadata_snapshot(revisions[1])["files"]
        self.assertEqual(sorted(opened), sorted({file["sha256"]: file["path"] for file in changed}.values()))
        self.assertGreater(len(opened), 60)
        entry = next(file for file in changed if file["bytes"])
        blob = self.root / self.room_id / "blobs" / entry["sha256"]
        raw = blob.read_bytes()
        blob.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
        os.chmod(blob, 0o600)
        self.assertCode("project_storage_corrupt", lambda: self.workspace.metadata_with_digest(revisions[1]))

    def test_a_streamed_file_is_verified_and_refused_when_its_bytes_are_not_what_was_stored(self):
        # Catches: a streamed file encoded into a digest without checking its
        # bytes' SHA-256, or a truncated UTF-8 sequence at its end passing.
        revisions = self.history()
        entry = self.workspace.metadata_for_paths(["big.txt"], revisions[2])[0]
        blob = self.root / self.room_id / "blobs" / entry["sha256"]
        raw = blob.read_bytes()
        for broken in (raw[:-1] + b"\xe4", raw[:-1] + b"T"):
            self.forget()
            blob.write_bytes(broken)
            os.chmod(blob, 0o600)
            with patch.object(folder_workspace, "_STREAM_BYTES", 4):
                self.assertCode("project_storage_corrupt", lambda: self.workspace.metadata_with_digest(revisions[2]))
        blob.write_bytes(raw)
        os.chmod(blob, 0o600)
        self.forget()
        with patch.object(folder_workspace, "_STREAM_BYTES", 4):
            self.assertEqual(self.workspace.metadata_with_digest(revisions[2])[1],
                             project_digest(self.workspace.snapshot(revisions[2])))

    def test_apply_can_answer_without_reading_the_text_back(self):
        # Catches: a publish returning the new revision's full snapshot (every
        # changed file's text) to a caller that reads only its revision.
        revisions = self.history()
        entry = self.workspace.metadata_for_paths(["f001.txt"])[0]
        change = [{"path": "f001.txt", "previous_sha256": entry["sha256"], "content": "new\n"}]
        with patch.object(FolderWorkspace, "_summary", no_whole_text):
            applied = self.workspace.apply("codex", "light", revisions[-1], change, content=False)
            replayed = self.workspace.apply("codex", "light", revisions[-1], change, content=False)
        self.assertEqual(applied, {**self.workspace.metadata_snapshot(), "replayed": False})
        self.assertEqual(replayed, {**self.workspace.metadata_snapshot(), "replayed": True})
        self.assertEqual(self.workspace.apply("codex", "light", revisions[-1], change)["files"],
                         self.workspace.snapshot()["files"])
        self.assertCode("invalid_project_request", lambda: self.workspace.apply("codex", "x", 0, change, content=None))


class NativeObjectiveTextReadTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = native.NativeRoomServiceTests.asyncSetUp
    asyncTearDown = native.NativeRoomServiceTests.asyncTearDown
    settle = native.NativeRoomServiceTests.settle
    handler = native.NativeRoomServiceTests.handler
    create = native.NativeRoomServiceTests.create

    async def test_a_whole_native_objective_never_reads_the_projects_whole_text(self):
        WHOLE_READS.clear()
        # Catches: any of the paths a native room runs for each call (the next
        # call's prompt and binding, the call's end and publish, the wake that
        # hands out work, the objective's checkpoint, the actions) reading every
        # changed file's text again; and their bindings then differing from
        # project_digest of the full snapshot they were made for.
        bindings = []
        record = self.service.store.record_native_execution

        def recorded(job_id, observation, status, binding=None, *args, **kwargs):
            bindings.append(binding)
            return record(job_id, observation, status, binding, *args, **kwargs)
        with patch.object(FolderWorkspace, "_summary", no_whole_text), \
                patch.object(self.service.store, "record_native_execution", recorded):
            created = await self.create()
            await self.settle()
            room_id = created["room"]["id"]
            snapshot = self.service._snapshot(room_id)
            phases = [call["context"]["job"]["job_phase"] for call in self.fake.calls]
        self.assertEqual(WHOLE_READS, [])
        self.assertEqual(snapshot["objective"]["status"], "complete", snapshot["team"])
        self.assertTrue({"plan", "work", "review", "checkpoint", "checkpoint_review"} <= set(phases), phases)
        project = self.service._project(room_id)
        self.assertTrue(all("content" not in file for file in snapshot["project"]["files"]))
        self.assertEqual(snapshot["project"]["snapshot_sha256"], project_digest(project.snapshot()))
        task = snapshot["team"]["tasks"][0]
        self.assertEqual(task["result_digest"], project_digest(project.snapshot(task["result_revision"])))
        self.assertEqual(len(bindings), len(self.fake.calls))
        for binding in bindings:
            self.assertEqual(binding["digest"], project_digest(project.snapshot(binding["revision"])))

    async def test_the_media_list_and_an_svg_preview_read_only_the_files_they_show(self):
        # Catches: the media list no longer finding a picture that only a
        # changed Markdown document of a folder project mentions, an SVG
        # preview finding no text in a folder's summary, or either reading
        # every changed file's text (an open window asks for the media list
        # on every new event).
        (self.source / "media").mkdir()
        (self.source / "media/only-in-notes.png").write_bytes(base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aV1kAAAAASUVORK5CYII="))
        notes = "# Notes\n![Pixel](media/only-in-notes.png)\n"

        def handler(agent, context, cwd):
            if context["job"]["job_phase"] != "work":
                return self.handler(agent, context, cwd)
            (cwd / "main.py").write_text("VALUE = 2\n")
            (cwd / "notes.md").write_text(notes)
            (cwd / "chart.svg").write_text(SVG)
            return native.native_reply(context, [{"type": "complete", "task_id": context["task"]["id"],
                                                  "result": "Updated main and the notes."}])
        self.fake.handler = handler
        created = await self.create()
        await self.settle()
        room_id = created["room"]["id"]
        self.assertEqual(self.service._snapshot(room_id)["objective"]["status"], "complete")
        self.assertEqual(self.service._project(room_id).files_for_paths(["notes.md"])[0]["content"], notes)
        WHOLE_READS.clear()
        with patch.object(FolderWorkspace, "_summary", no_whole_text):
            media = await self.service.list_room_media(room_id)
        self.assertEqual(WHOLE_READS, [])
        found = [asset for asset in media["assets"] if asset["path"] == "media/only-in-notes.png"]
        self.assertEqual(len(found), 1, media["assets"])
        self.assertEqual(found[0]["source"]["document_path"], "notes.md")
        # An SVG preview reads that one file, not the project's text.
        revision = self.service._project(room_id).metadata_snapshot()["revision"]
        with patch.object(FolderWorkspace, "_summary", no_whole_text):
            preview = await self.service.preview_room(room_id, revision, "chart.svg")
        self.assertEqual(WHOLE_READS, [])
        self.assertEqual((preview["content_type"], preview["path"]), ("image/svg+xml", "chart.svg"))


class FolderDeliveryTextReadTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = folder_service.FolderServiceTests.asyncSetUp
    asyncTearDown = folder_service.FolderServiceTests.asyncTearDown
    settle = folder_service.FolderServiceTests.settle
    create = folder_service.FolderServiceTests.create
    assert_source_unchanged = folder_service.FolderServiceTests.assert_source_unchanged
    run_required_review_scenario = folder_service.FolderServiceTests.run_required_review_scenario

    async def test_a_delivered_file_of_a_folder_room_is_read_back_alone(self):
        # Catches: reading a delivered file of a host-written folder room
        # (project_folder) from a summary that has no text, which refuses
        # every such read as a changed binding, or reading every changed
        # file's text to answer it.
        snapshot = await self.run_required_review_scenario(content="NEW_RESULT = 7\n")
        run, task = snapshot["current_run"], snapshot["team"]["tasks"][0]
        delivered = task["result_files"][0]
        WHOLE_READS.clear()
        with patch.object(FolderWorkspace, "_summary", no_whole_text):
            body = await self.service.read_delivery_file(snapshot["room"]["id"], run_id=run["id"], revision=run["revision"],
                                                         digest=run["digest"], path=delivered["path"], sha256=delivered["sha256"])
        self.assertEqual(WHOLE_READS, [])
        self.assertEqual((body["path"], body["content"]), ("new/新成果.txt", "NEW_RESULT = 7\n"))


if __name__ == "__main__":
    unittest.main()
