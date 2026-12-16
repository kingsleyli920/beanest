"""Private trees cost the disk only what partners change, and leftovers go.

Real files on the test machine's file system. Sharing is checked by where a
file's first byte lies on the device (F_LOG2PHYS_EXT), so it is only checked
where the volume clones (APFS); elsewhere the byte-copy path must still work.
"""
import asyncio
import fcntl
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from local_agent_coordinator import file_clone, private_trees
from local_agent_coordinator.agent_registry import default_registry
from local_agent_coordinator.native_workspace import (
    NativeWorkspaceError, collect_changes, prepare_workspace, share_unchanged, storage_shared,
)
from local_agent_coordinator.room_service import RoomService
from test_native_room_service import NativeTransport, native_reply
from test_team_store import proposal
from wait_support import within

BIG = 192 * 1024


def device_offset(path):
    """Where byte 0 of the file lies on its device, or None where this cannot be read."""
    if sys.platform != "darwin":
        return None
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
        result = fcntl.fcntl(descriptor, 65, struct.pack("=Iqq", 0, 1, 0))  # F_LOG2PHYS_EXT
        return struct.unpack("=Iqq", result)[2]
    except OSError:
        return None
    finally:
        os.close(descriptor)


def byte_copy_in_place(path):
    """Rewrite a file as an older version left it: its own bytes on its own storage, same mode and times."""
    path = Path(path)
    info = path.stat()
    raw = path.read_bytes()
    temporary = path.with_name(".old-" + str(uuid4()))
    with temporary.open("xb") as output:
        output.write(raw)
        output.flush()
        os.fsync(output.fileno())
    os.chmod(temporary, info.st_mode & 0o777)
    os.utime(temporary, ns=(info.st_atime_ns, info.st_mtime_ns))
    os.replace(temporary, path)


CLONES = file_clone.available() and sys.platform == "darwin"


class ExportFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        self.addCleanup(self.temporary.cleanup)

    def export(self, name, files):
        root = self.root / name
        root.mkdir(mode=0o700)
        entries = []
        for path, raw in files.items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            with target.open("rb") as stream:
                os.fsync(stream.fileno())
            entries.append({"path": path, "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw),
                            "text": False, "executable": False})
        return root, {"files": entries}

    def stored(self, source):
        """stored() over an export: opens the file holding a sha256's bytes."""
        by_sha = {hashlib.sha256(path.read_bytes()).hexdigest(): path for path in source.rglob("*") if path.is_file()}
        def open_stored(sha, size):
            path = by_sha.get(sha)
            return os.open(path, os.O_RDONLY) if path is not None and path.stat().st_size == size else None
        return open_stored


class CloneCopyTests(ExportFixture):
    @unittest.skipUnless(CLONES, "the volume cannot clone")
    def test_a_new_private_tree_and_its_baseline_share_the_exports_storage(self):
        # Catches a private copy written byte by byte again: each one costs the project's size on disk.
        source, manifest = self.export("source", {"art/big.bin": os.urandom(BIG), "small.txt": b"one\n"})
        before = time.time()
        receipt = prepare_workspace(self.root / "tree", source, manifest)
        project = Path(receipt["project"])
        sha = manifest["files"][0]["sha256"]
        self.assertEqual(device_offset(project / "art/big.bin"), device_offset(source / "art/big.bin"))
        self.assertEqual(device_offset(project.parent / "baseline-objects" / sha), device_offset(source / "art/big.bin"))
        self.assertEqual((project / "art/big.bin").read_bytes(), (source / "art/big.bin").read_bytes())
        # A clone keeps its source's time; a private copy reads as written now, as a byte copy did.
        self.assertGreaterEqual((project / "art/big.bin").stat().st_mtime, before - 1)
        self.assertEqual((project / "art/big.bin").stat().st_mode & 0o777, 0o600)
        self.assertTrue(storage_shared(project))

    def test_a_clone_that_does_not_hold_the_listed_bytes_is_refused_and_left_nowhere(self):
        # Catches the clone path skipping the byte check, or leaving its temporary file behind.
        source, manifest = self.export("source", {"big.bin": os.urandom(BIG)})
        manifest["files"][0]["sha256"] = "0" * 64
        with self.assertRaisesRegex(NativeWorkspaceError, "native_export_changed"):
            prepare_workspace(self.root / "tree", source, manifest)
        self.assertFalse((self.root / "tree").exists())
        self.assertEqual(sorted(path.name for path in source.iterdir()), ["big.bin"])

    def test_where_the_volume_cannot_clone_the_tree_is_copied_byte_by_byte(self):
        # Catches the fallback for other file systems (and Linux) going missing behind the clone path.
        source, manifest = self.export("source", {"big.bin": os.urandom(BIG), "run.sh": b"#!/bin/sh\n"})
        manifest["files"][1]["executable"] = True
        with patch.object(file_clone, "clone_fd", return_value=False) as clone:
            receipt = prepare_workspace(self.root / "tree", source, manifest)
        self.assertTrue(clone.called)
        project = Path(receipt["project"])
        self.assertEqual((project / "big.bin").read_bytes(), (source / "big.bin").read_bytes())
        self.assertEqual((project / "run.sh").stat().st_mode & 0o777, 0o700)
        if CLONES:
            self.assertNotEqual(device_offset(project / "big.bin"), device_offset(source / "big.bin"))


@unittest.skipUnless(CLONES, "the volume cannot clone")
class ShareUnchangedTests(ExportFixture):
    def old_tree(self, files):
        """A tree as an older version prepared it: byte copies, no mark."""
        source, manifest = self.export("source", files)
        with patch.object(file_clone, "clone_fd", return_value=False):
            receipt = prepare_workspace(self.root / "tree", source, manifest)
        project = Path(receipt["project"])
        (project.parent / "storage-shared").unlink()
        return source, receipt, project

    def test_unchanged_files_share_storage_and_nothing_reads_as_a_change(self):
        # Catches the space-saving pass being seen as the partner's edit (a mode, a time, a byte or a
        # file gone), touching a partner's own edit, or dropping an attribute someone else set.
        files = {"art/a.bin": os.urandom(BIG), "art/edited.bin": os.urandom(BIG), "art/tagged.bin": os.urandom(BIG),
                 "small.txt": b"small\n", "run.sh": os.urandom(BIG)}
        source, receipt, project = self.old_tree(files)
        os.chmod(project / "run.sh", 0o700)
        os.utime(project / "art/a.bin", ns=(1_000_000_000, 2_000_000_000))
        edited = bytearray(files["art/edited.bin"])
        edited[0] ^= 1
        (project / "art/edited.bin").write_bytes(bytes(edited))
        subprocess.run(["xattr", "-w", "com.example.tag", "kept", str(project / "art/tagged.bin")], check=True)
        (project / "notes.md").write_text("A partner's new file.\n")
        everything = sorted(files) + ["notes.md"]
        changes_before = collect_changes(project, receipt, everything)
        git = ["git", "-C", str(project), "status", "--porcelain", "--untracked-files=all"]
        status_before = subprocess.run(git, capture_output=True, text=True, check=True).stdout
        stats_before = {name: (project / name).stat() for name in ("small.txt", "art/edited.bin", "art/tagged.bin")}
        a_before = (project / "art/a.bin").stat()
        self.assertNotEqual(device_offset(project / "art/a.bin"), device_offset(source / "art/a.bin"))

        replaced = share_unchanged(project, receipt, self.stored(source))

        # a.bin and run.sh in the tree, and their two baseline objects (edited.bin's and tagged.bin's too).
        self.assertEqual(replaced["files"], 6, replaced)
        for name in ("art/a.bin", "run.sh"):
            self.assertEqual(device_offset(project / name), device_offset(source / name), name)
            self.assertEqual((project / name).read_bytes(), files[name])
        for name in ("art/a.bin", "art/edited.bin"):
            sha = hashlib.sha256(files[name]).hexdigest()
            self.assertEqual(device_offset(project.parent / "baseline-objects" / sha), device_offset(source / name))
        after = (project / "art/a.bin").stat()
        self.assertEqual((after.st_mode, after.st_mtime_ns), (a_before.st_mode, 2_000_000_000))
        self.assertEqual((project / "run.sh").stat().st_mode & 0o777, 0o700)
        for name, info in stats_before.items():
            self.assertEqual((project / name).stat().st_ino, info.st_ino, name)
        self.assertEqual((project / "art/edited.bin").read_bytes(), bytes(edited))
        tag = subprocess.run(["xattr", "-p", "com.example.tag", str(project / "art/tagged.bin")], capture_output=True, text=True)
        self.assertEqual(tag.stdout.strip(), "kept")
        self.assertEqual(collect_changes(project, receipt, everything), changes_before)
        self.assertEqual(subprocess.run(git, capture_output=True, text=True, check=True).stdout, status_before)
        self.assertTrue(storage_shared(project))

    def test_a_file_written_while_the_pass_reads_it_stays_the_writers(self):
        # Catches the pass putting the old bytes back over a write that landed after it read the file.
        source, receipt, project = self.old_tree({"big.bin": os.urandom(BIG)})
        stored = self.stored(source)
        writes = []
        def write_then_open(sha, size):
            # The project file is shared first; write only then, so a later lookup cannot hide the result.
            if not writes:
                (project / "big.bin").write_bytes(b"written meanwhile")
                writes.append(sha)
            return stored(sha, size)
        share_unchanged(project, receipt, write_then_open)
        self.assertEqual(len(writes), 1)
        self.assertEqual((project / "big.bin").read_bytes(), b"written meanwhile")
        self.assertEqual(sorted(path.name for path in project.iterdir() if path.name.startswith(".beanest")), [])

    def test_a_stored_version_with_other_bytes_is_not_used(self):
        # Catches a wrong or damaged stored version replacing a file's bytes.
        source, receipt, project = self.old_tree({"big.bin": os.urandom(BIG)})
        wrong = self.root / "wrong.bin"
        wrong.write_bytes(os.urandom(BIG))
        kept = (project / "big.bin").read_bytes()
        share_unchanged(project, receipt, lambda sha, size: os.open(wrong, os.O_RDONLY))
        self.assertEqual((project / "big.bin").read_bytes(), kept)
        self.assertEqual(sorted(path.name for path in project.iterdir() if path.name.startswith(".beanest")), [])


class PrivateTreeServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.source = self.root / "source"
        (self.source / "art").mkdir(parents=True)
        (self.source / "main.py").write_text("VALUE = 1\n")
        self.big = os.urandom(BIG)
        (self.source / "art" / "big.bin").write_bytes(self.big)
        self.fake = NativeTransport()
        self.fake.handler = self.handler
        self.service = self.start()
        self.registration = await self.service.register_project("Example", str(self.source), selection_kind="folder")

    async def asyncTearDown(self):
        await self.service.shutdown()
        self.temp.cleanup()

    def start(self):
        service = RoomService(self.root / "rooms.sqlite3", self.root / "workspaces", native_invoke=self.fake,
                              registry=default_registry())
        service._upkeep.join(10)
        return service

    async def restart(self):
        await self.service.shutdown()
        self.service = self.start()

    def handler(self, agent, context, cwd):
        phase, board, task = context["job"]["job_phase"], context["team"], context["task"]
        if phase in {"plan", "coordinate"}:
            commands = []
            if not board["tasks"] and agent == board["plan_author"]:
                commands += [proposal("T1", paths=["main.py"], capability="python"), {"type": "claim", "task_id": "T1"}]
            if board["tasks"] or commands:
                commands.append({"type": "plan_ready"})
            return native_reply(context, commands)
        if phase == "work":
            (cwd / "main.py").write_text("VALUE = 2\n")
            return native_reply(context, [{"type": "complete", "task_id": task["id"], "result": "Updated main."}])
        if phase == "review":
            return native_reply(context, [{"type": "review", "task_id": task["id"], "verdict": "accept", "reason": "Read it."}])
        if phase == "checkpoint":
            return native_reply(context, [{"type": "checkpoint", "decision": "complete", "summary": "Done.", "next_goal": None,
                "scope_reference": context["objective"]["original_goal"], "question": None}])
        if phase == "checkpoint_review":
            return native_reply(context, [{"type": "checkpoint_review", "verdict": "accept", "reason": "Matches.",
                "proposal_digest": context["objective"]["checkpoint_proposal"]["proposal_digest"]}])
        return native_reply(context)

    async def settle(self):
        async def wait():
            while tasks := [task for task in self.service._workers.values() if not task.done()]:
                await asyncio.gather(*tasks, return_exceptions=True)
        await within(wait(), 20)

    async def finished_room(self):
        created = await self.service.create_room("Update the value.", "claude", str(uuid4()), mode="native_project",
            project_id=self.registration["project"]["id"], participants=["claude", "codex"], work_mode="build",
            runtime_settings={"permission": "full_access", "members": {}}, execution_policy={"mode": "autonomous"})
        await self.settle()
        room_id = created["room"]["id"]
        self.assertEqual(self.service.store.snapshot(room_id)["objective"]["status"], "complete")
        return room_id

    def strays(self, room_id):
        """Leftovers an older version or a stopped service could leave: returns (paths, partners' folders)."""
        runtime = self.root
        empty = runtime / "native-transfers" / room_id / str(uuid4())
        half = runtime / "native-transfers" / room_id / str(uuid4())
        replaced = runtime / "native-workspaces" / room_id / ("claude-" + str(uuid4()))
        export = runtime / "native-exports" / room_id / str(uuid4())
        empty.mkdir(parents=True)
        for folder in (half / "receiver" / "project", half / "canonical", replaced / "project", export):
            folder.mkdir(parents=True)
            (folder / "file.txt").write_text("left behind\n")
        return [empty, half, replaced, export], [str(half / "receiver" / "project"), str(replaced / "project")]

    def trees(self, room_id):
        return {provider: json.loads(raw)["project"] for provider, raw in self.service.store.native_workspace_rows(room_id)}

    async def test_a_restart_removes_trees_nothing_refers_to_and_keeps_their_sessions_cleanable(self):
        # Catches leftovers staying for good (a failed or interrupted handover kept a whole project),
        # a tree still in use being taken, and a later room deletion losing track of the removed
        # trees' sessions. The removal is not activity: the room keeps its place in the task list.
        room_id = await self.finished_room()
        kept = self.trees(room_id)
        self.assertEqual(sorted(kept), ["claude", "codex"])
        leftovers, folders = self.strays(room_id)
        held = {project: (Path(project) / "main.py").read_text() for project in kept.values()}
        updated = self.service.store.snapshot(room_id, events=False)["room"]["updated_at"]
        await self.restart()
        for path in leftovers:
            self.assertFalse(path.exists(), path)
        self.assertEqual(list((self.root / private_trees.TRASH).iterdir()), [])
        for project, text in held.items():
            self.assertEqual((Path(project) / "main.py").read_text(), text)
        snapshot = self.service.store.snapshot(room_id)
        released = [event for event in snapshot["events"] if event["kind"] == "native_private_trees_released"]
        self.assertEqual([sorted(event["projects"]) for event in released], [sorted(folders)])
        self.assertEqual(snapshot["room"]["updated_at"], updated)
        targets = self.service._native_session_cleanup_targets(room_id)
        self.assertTrue(targets)
        for target in targets:
            self.assertTrue(set(folders) <= set(target["owned_cwds"]), target["owned_cwds"])
        await self.restart()  # Nothing new to remove: nothing more is recorded.
        snapshot = self.service.store.snapshot(room_id)
        self.assertEqual(len([event for event in snapshot["events"] if event["kind"] == "native_private_trees_released"]), 1)

    async def test_archiving_a_room_removes_its_unreferenced_trees_and_keeps_its_partners(self):
        # Catches an archived room keeping its leftovers, or losing the trees a restore needs.
        room_id = await self.finished_room()
        kept = self.trees(room_id)
        leftovers, _ = self.strays(room_id)
        await self.service.set_room_lifecycle(room_id, "archive", "archive-request")
        async def done():
            while (await self.service.read_lifecycle_operation(request_id="archive-request"))["lifecycle_operation"]["status"] == "pending":
                await asyncio.gather(*[task for task in self.service._lifecycle_tasks.values() if not task.done()])
        await within(done(), 10)
        for path in leftovers[:3]:  # The exports bucket is only swept when the service starts.
            self.assertFalse(path.exists(), path)
        for project in kept.values():
            self.assertTrue((Path(project) / "main.py").is_file(), project)

    @unittest.skipUnless(CLONES, "the volume cannot clone")
    async def test_a_handover_copy_nobody_took_goes_with_its_folder(self):
        # Catches a dropped handover leaving its empty folder behind for good (an older version left
        # dozens), and the drop taking a copy the receiver did take or a folder still holding something.
        room_id = await self.finished_room()
        taken = self.service.store.native_workspace(room_id, "codex")
        held = (Path(taken["project"]) / "main.py").read_text()
        transfers = self.root / "native-transfers" / room_id
        dropped = transfers / str(uuid4()) / "receiver" / "project"
        crowded = transfers / str(uuid4()) / "receiver" / "project"
        for project in (dropped, crowded):
            project.mkdir(parents=True)
            (project / "main.py").write_text("VALUE = 2\n")
        (crowded.parent.parent / "note.txt").write_text("still here\n")
        self.service._discard_partial_receiver(room_id, "codex", {"project": str(dropped)})
        self.service._discard_partial_receiver(room_id, "codex", {"project": str(crowded)})
        self.service._discard_partial_receiver(room_id, "codex", {"project": taken["project"]})
        self.assertEqual(sorted(path.name for path in transfers.iterdir()), [crowded.parent.parent.name])
        self.assertEqual([path.name for path in crowded.parent.parent.iterdir()], ["note.txt"])
        self.assertEqual((Path(taken["project"]) / "main.py").read_text(), held)

    async def test_a_rooms_private_trees_share_the_shared_copys_storage(self):
        # Catches the export or a partner's tree being written byte by byte: each partner and each
        # parallel session would cost the whole project again.
        room_id = await self.finished_room()
        sha = hashlib.sha256(self.big).hexdigest()
        stored = device_offset(self.root / "folder-artifacts" / room_id / "blobs" / sha)
        for project in self.trees(room_id).values():
            project = Path(project)
            self.assertEqual(device_offset(project / "art" / "big.bin"), stored, project)
            self.assertEqual(device_offset(project.parent / "baseline-objects" / sha), stored, project)
            self.assertEqual((project / "art" / "big.bin").read_bytes(), self.big)
        self.assertEqual(list((self.root / "native-exports" / room_id).iterdir()), [])

    @unittest.skipUnless(CLONES, "the volume cannot clone")
    async def test_an_older_idle_tree_shares_storage_after_a_restart(self):
        # Catches the space of trees an older version copied staying taken until their partner works
        # again, and the pass touching a tree whose call is running.
        room_id = await self.finished_room()
        project = Path(self.trees(room_id)["codex"])
        sha = hashlib.sha256(self.big).hexdigest()
        stored = self.root / "folder-artifacts" / room_id / "blobs" / sha
        for path in (project / "art" / "big.bin", project.parent / "baseline-objects" / sha):
            byte_copy_in_place(path)
            self.assertNotEqual(device_offset(path), device_offset(stored))
        (project.parent / "storage-shared").unlink()
        state = self.service.store.native_workspace(room_id, "codex")
        changes = collect_changes(project, state, ["main.py", "art/big.bin"])
        await self.restart()
        for path in (project / "art" / "big.bin", project.parent / "baseline-objects" / sha):
            self.assertEqual(device_offset(path), device_offset(stored), path)
        self.assertEqual(collect_changes(project, state, ["main.py", "art/big.bin"]), changes)
        self.assertTrue(storage_shared(project))

    @unittest.skipUnless(CLONES, "the volume cannot clone")
    async def test_a_partners_next_call_shares_its_older_tree_after_upkeep_lets_go(self):
        # Catches an older tree left as a full copy when its partner works again, and a call's
        # preparation running while the host's upkeep holds the same tree.
        room_id = await self.finished_room()
        project = Path(self.trees(room_id)["claude"])
        sha = hashlib.sha256(self.big).hexdigest()
        stored = self.root / "folder-artifacts" / room_id / "blobs" / sha
        byte_copy_in_place(project / "art" / "big.bin")
        (project.parent / "storage-shared").unlink()
        key = (room_id, "claude")
        self.assertTrue(self.service._hold_tree(key, wait=False))
        before = len(self.fake.calls)
        snapshot = await self.service.read_room(room_id)
        binding = {name: snapshot["current_run"][name] for name in ("revision", "digest")}
        await self.service.objective_action(room_id, "reassess-objective", str(uuid4()), run_id=snapshot["current_run"]["id"], **binding)
        await asyncio.sleep(0.6)
        self.assertEqual(len(self.fake.calls), before)  # Its preparation waits for the tree.
        self.service._release_tree(key)
        await self.settle()
        self.assertEqual([call["agent"] for call in self.fake.calls[before:]][:1], ["claude"])
        self.assertEqual(device_offset(project / "art" / "big.bin"), device_offset(stored))
        self.assertTrue(storage_shared(project))
        self.assertEqual(self.service.store.snapshot(room_id)["objective"]["status"], "complete")


if __name__ == "__main__":
    unittest.main()
