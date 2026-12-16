"""A room's private trees take their git baseline from the room's packs instead of compressing the project again.

Real files, real git. Every tree must stay a whole repository of its own: what a
partner sees and does with git in it is checked as a partner would do it, with
the store gone too. Where the volume clones (APFS), the tree's packs must lie on
the same storage as the store's (F_LOG2PHYS_EXT); elsewhere they are copies.
"""
import asyncio
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from local_agent_coordinator import baseline_packs, file_clone, native_workspace, private_trees
from local_agent_coordinator.agent_registry import default_registry
from local_agent_coordinator.native_workspace import NativeWorkspaceError, _git, prepare_workspace
from local_agent_coordinator.room_purge import purge_room_files
from local_agent_coordinator.room_service import RoomService
from local_agent_coordinator.room_store import RoomStore
from test_native_room_service import NativeTransport
from test_private_tree_storage import BIG, CLONES, PrivateTreeServiceTests, device_offset
from wait_support import within

ROOM = "7f6d2c1e-4b3a-4c5d-8e9f-0a1b2c3d4e5f"


def git(project, *args, check=True):
    """git as a partner runs it: the user's own config ignored, automatic maintenance left on."""
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    result = subprocess.run(["git", "-C", str(project), "-c", "user.name=Partner", "-c", "user.email=partner@example.invalid",
                             *args], capture_output=True, text=True, env=environment, timeout=60)
    if check and result.returncode:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr}")
    return result


def loose(project):
    """Loose objects in a tree's .git (the store never holds a commit, so its own commit stays loose)."""
    objects = Path(project) / ".git" / "objects"
    return sorted(prefix.name + name.name for prefix in objects.iterdir() if len(prefix.name) == 2 for name in prefix.iterdir())


def packs(folder):
    return sorted(path.name[:-4] for path in Path(folder).glob("pack-*.idx"))


def pack_objects(folder, stem):
    """Object ids a version 2 SHA-1 index lists, read here: `git show-index` crashes outside a repository in git 2.47."""
    index = (Path(folder) / (stem + ".idx")).read_bytes()
    assert index[:8] == b"\377tOc\0\0\0\2", index[:8]
    names = 8 + 256 * 4
    count = int.from_bytes(index[names - 4:names], "big")
    return {index[names + 20 * n:names + 20 * (n + 1)].hex() for n in range(count)}


def intact(folder, stem):
    """A pack ends with the checksum its index records just before the index's own."""
    pack = (Path(folder) / (stem + ".pack")).read_bytes()
    index = (Path(folder) / (stem + ".idx")).read_bytes()
    return pack[-20:] == index[-40:-20]


def blob_id(raw):
    return hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()


class StoreFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        self.addCleanup(self.temporary.cleanup)
        self.packs = self.root / "native-baseline-packs" / ROOM
        self.store = self.packs / "sha1"
        self.count = 0
        (self.root / "trees").mkdir(mode=0o700)

    def export(self, files, name=None):
        self.count += 1
        root = self.root / ("export-" + (name or str(self.count)))
        root.mkdir(mode=0o700)
        entries = []
        for path, raw in files.items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            entries.append({"path": path, "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw),
                            "text": False, "executable": False})
        return root, {"files": entries}

    def tree(self, files, name=None, **kwargs):
        source, manifest = self.export(files, name)
        receipt = prepare_workspace(self.root / "trees" / (name or f"t{self.count}"), source, manifest,
                                    baseline_packs=self.packs, **kwargs)
        return Path(receipt["project"]), receipt

    def project_files(self):
        files = {f"src/module{index}.py": f"VALUE = {index}\n".encode() * 40 for index in range(12)}
        files["art/big.bin"] = os.urandom(BIG)
        files["art/other.bin"] = os.urandom(BIG)
        files["empty.txt"] = b""
        return files


class BaselineFromRoomPacksTests(StoreFixture):
    def test_a_second_tree_writes_no_object_its_room_already_holds(self):
        # Catches each tree compressing the whole project into its own .git again (2.5G a tree on a large
        # project), and the store's packs being copied byte by byte where the volume can clone.
        files = self.project_files()
        first, _ = self.tree(files)
        stored = packs(self.store)
        self.assertEqual(len(stored), 2)  # Every file in one pass, then the folders' tree objects.
        second, receipt = self.tree(files)
        self.assertEqual(loose(second), [receipt["baseline_commit"]])
        self.assertEqual(packs(second / ".git" / "objects" / "pack"), stored)
        self.assertEqual(packs(self.store), stored)
        if CLONES:
            for stem in stored:
                self.assertEqual(device_offset(second / ".git" / "objects" / "pack" / (stem + ".pack")),
                                 device_offset(self.store / (stem + ".pack")))
        self.assertEqual(git(second, "status", "--porcelain").stdout, "")
        self.assertEqual(git(second, "log", "--format=%s").stdout, "Private workspace baseline\n")
        self.assertEqual(git(second, "fsck", "--strict").returncode, 0)
        self.assertEqual(loose(first), [git(first, "rev-parse", "HEAD").stdout.strip()])

    def test_no_tree_holds_another_trees_baseline_commit(self):
        # Catches the store taking a tree's commit: every later tree would show another baseline's history.
        files = self.project_files()
        first, one = self.tree(files)
        # Another revision: the same files committed in the same second would make the same commit.
        second, two = self.tree({**files, "src/module0.py": b"VALUE = 'next'\n"})
        self.assertNotEqual(one["baseline_commit"], two["baseline_commit"])
        self.assertEqual(git(second, "cat-file", "-e", one["baseline_commit"], check=False).returncode, 1)
        self.assertNotIn("dangling commit", git(second, "fsck").stdout)
        self.assertEqual(git(second, "log", "--all", "--format=%H").stdout, two["baseline_commit"] + "\n")

    def test_a_changed_file_adds_only_its_own_objects_and_the_next_tree_finds_them(self):
        # Catches a tree writing the unchanged files again, and what one tree added being lost for the next.
        files = self.project_files()
        self.tree(files)
        before = set(packs(self.store))
        files["src/module3.py"] = b"VALUE = 'changed'\n"
        changed, receipt = self.tree(files)
        added = sorted(set(packs(self.store)) - before)
        self.assertEqual(len(added), 1)
        # The new blob, the src folder's tree and the root tree: nothing else.
        self.assertEqual(len(pack_objects(self.store, added[0])), 3)
        self.assertIn(blob_id(b"VALUE = 'changed'\n"), pack_objects(self.store, added[0]))
        self.assertEqual(loose(changed), [receipt["baseline_commit"]])
        again, receipt = self.tree(files)
        self.assertEqual(sorted(packs(self.store)), sorted(before | set(added)))
        self.assertEqual(loose(again), [receipt["baseline_commit"]])
        self.assertEqual(git(again, "show", "HEAD:src/module3.py").stdout, "VALUE = 'changed'\n")

    def test_git_in_the_tree_works_as_in_any_repository_even_with_the_store_gone(self):
        # Catches a tree that depends on the store (as alternates would): removing the room's packs
        # must not take anything from a partner's diff, checkout, stash, commit or history.
        files = self.project_files()
        self.tree(files)
        project, receipt = self.tree(files)
        held = packs(project / ".git" / "objects" / "pack")
        shutil.rmtree(self.packs)
        (project / "src/module1.py").write_bytes(b"VALUE = 'edited'\n")
        self.assertEqual(git(project, "status", "--porcelain").stdout, " M src/module1.py\n")
        diff = git(project, "diff").stdout
        self.assertIn("-VALUE = 1\n", diff)
        self.assertIn("+VALUE = 'edited'\n", diff)
        git(project, "stash")
        self.assertEqual((project / "src/module1.py").read_bytes(), b"VALUE = 1\n" * 40)
        git(project, "stash", "pop")
        git(project, "checkout", "--", "src/module1.py")
        self.assertEqual((project / "src/module1.py").read_bytes(), b"VALUE = 1\n" * 40)
        self.assertEqual((project / "art/big.bin").read_bytes(), files["art/big.bin"])
        (project / "art/big.bin").write_bytes(b"replaced")
        git(project, "commit", "-qam", "Partner change")
        self.assertEqual(git(project, "log", "--format=%s").stdout, "Partner change\nPrivate workspace baseline\n")
        self.assertEqual(subprocess.run(["git", "-C", str(project), "cat-file", "blob", f"{receipt['baseline_commit']}:art/big.bin"],
                                        capture_output=True, check=True).stdout, files["art/big.bin"])
        self.assertEqual(git(project, "fsck", "--strict").returncode, 0)
        # The partner's commit triggered git's own maintenance: nothing to repack, the packs stay as cloned.
        time.sleep(1)
        self.assertEqual(packs(project / ".git" / "objects" / "pack"), held)

    def test_a_store_holding_mostly_old_versions_is_rewritten_as_the_newest_baseline(self):
        # Catches the store only ever growing: once it holds more than twice what the newest baseline
        # needs, it must keep exactly that baseline's objects, and older trees must not notice.
        files = self.project_files()
        big = files["art/big.bin"]
        old, old_receipt = self.tree(files)
        for name in ("art/big.bin", "art/other.bin"):
            files.pop(name)
        files["art/new.bin"] = b"small\n"
        with patch.object(baseline_packs, "SLACK", 0):
            newest, receipt = self.tree(files)
        stored = packs(self.store)
        self.assertEqual(len(stored), 1)
        expected = set(git(newest, "rev-list", "--objects", "--no-object-names", "HEAD").stdout.split())
        self.assertEqual(pack_objects(self.store, stored[0]), expected - {receipt["baseline_commit"]})
        self.assertEqual(packs(newest / ".git" / "objects" / "pack"), stored)
        self.assertEqual(loose(newest), [receipt["baseline_commit"]])
        self.assertEqual(git(newest, "fsck", "--strict").returncode, 0)
        self.assertEqual(git(old, "fsck", "--strict").returncode, 0)
        self.assertEqual(subprocess.run(["git", "-C", str(old), "cat-file", "blob", "HEAD:art/big.bin"],
                                        capture_output=True, check=True).stdout, big)
        self.assertEqual(old_receipt["baseline_commit"], git(old, "rev-parse", "HEAD").stdout.strip())

    def test_many_small_packs_are_merged_into_one_beside_the_largest(self):
        # Catches the store's pack count growing without bound: every new tree clones all of them, and past
        # git's limit of 50 a partner's next commit would repack the whole project into the tree.
        files = self.project_files()
        for index in range(10):
            files[f"notes/n{index}.txt"] = f"note {index}\n".encode()
            project, receipt = self.tree(files)
            self.assertEqual(loose(project), [receipt["baseline_commit"]])
        # 2 from the first tree, one more per tree; at 9 all but the largest became one, then 2 more.
        self.assertEqual(len(packs(self.store)), 4)
        self.assertEqual(git(project, "fsck", "--strict").returncode, 0)
        self.assertEqual(len(packs(project / ".git" / "objects" / "pack")), 4)
        largest = max(packs(self.store), key=lambda stem: (self.store / (stem + ".pack")).stat().st_size)
        self.assertIn(blob_id(files["art/big.bin"]), pack_objects(self.store, largest))

    def test_trees_prepared_at_once_compress_a_large_project_once(self):
        # Catches the first trees of a room each compressing the whole of a large project: the second must
        # wait for the first one's packs and start from them. (This project counts as large here.)
        files = self.project_files()
        store = baseline_packs.open_store(self.packs, "sha1")
        store.acquire(lambda: None)
        results, errors = {}, []
        def prepare(name, extra):
            try:
                results[name] = self.tree({**files, extra: name.encode()}, name=name)
            except BaseException as error:
                errors.append(error)
        threads = [threading.Thread(target=prepare, args=(name, f"{name}.txt")) for name in ("one", "two")]
        with patch.object(native_workspace, "_COMPRESS_ONCE", 1):
            for thread in threads:
                thread.start()
            time.sleep(0.5)
            self.assertFalse(any((self.root / "trees" / name / "project" / ".git" / "index").exists() for name in ("one", "two")))
            store.release()
            for thread in threads:
                thread.join(60)
        self.assertEqual(errors, [])
        big = blob_id(files["art/big.bin"])
        self.assertEqual(len([stem for stem in packs(self.store) if big in pack_objects(self.store, stem)]), 1)
        for project, receipt in results.values():
            self.assertEqual(loose(project), [receipt["baseline_commit"]])
            self.assertEqual(git(project, "status", "--porcelain").stdout, "")

    def test_only_a_large_projects_first_tree_keeps_the_others_waiting(self):
        # Catches a small project's trees queueing behind the first one's whole git add (three partners
        # starting at once each waited out the others), and a large project's first add no longer holding
        # the others off.
        real, held = native_workspace._git, []
        def probe(root, *args, **options):
            if "add" in args:
                descriptor = os.open(self.packs / "lock", os.O_RDWR)
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held.append(False)
                except BlockingIOError:
                    held.append(True)
                finally:
                    os.close(descriptor)
            return real(root, *args, **options)
        files = self.project_files()
        with patch.object(native_workspace, "_git", probe):
            small, _ = self.tree(files, name="small")
            shutil.rmtree(self.packs)
            with patch.object(native_workspace, "_COMPRESS_ONCE", 1):
                large, _ = self.tree(files, name="large")
        self.assertEqual(held, [False, True])
        for project in (small, large):
            self.assertEqual(git(project, "status", "--porcelain").stdout, "")
            self.assertEqual(git(project, "fsck", "--strict").returncode, 0)

    def test_a_preparation_waiting_for_the_store_can_be_cancelled(self):
        # Catches a stopping service or a withdrawn call left waiting on another tree's baseline.
        store = baseline_packs.open_store(self.packs, "sha1")
        store.acquire(lambda: None)
        self.addCleanup(store.release)
        stop, raised = threading.Event(), []
        def prepare():
            try:
                self.tree(self.project_files(), name="waiting", cancelled=stop.is_set)
            except NativeWorkspaceError as error:
                raised.append(error.code)
        thread = threading.Thread(target=prepare)
        thread.start()
        time.sleep(0.5)
        self.assertTrue(thread.is_alive())
        stop.set()
        thread.join(10)
        self.assertEqual(raised, ["native_preparation_cancelled"])
        self.assertFalse((self.root / "trees" / "waiting").exists())

    def test_where_the_volume_cannot_clone_the_packs_are_copied(self):
        # Catches the copy fallback (other file systems, Linux) going missing behind the clone path.
        files = self.project_files()
        with patch.object(file_clone, "clone_fd", return_value=False) as clone:
            self.tree(files)
            project, receipt = self.tree(files)
        self.assertTrue(clone.called)
        for stem in packs(self.store):
            self.assertEqual((project / ".git/objects/pack" / (stem + ".pack")).read_bytes(),
                             (self.store / (stem + ".pack")).read_bytes())
            self.assertEqual((project / ".git/objects/pack" / (stem + ".pack")).stat().st_mode & 0o777, 0o444)
        self.assertEqual(loose(project), [receipt["baseline_commit"]])
        self.assertEqual(git(project, "fsck", "--strict").returncode, 0)

    def test_a_damaged_store_pack_is_not_taken_into_a_tree(self):
        # Catches a tree trusting a pack cut short (its end no longer matches its index): the tree's git
        # would fail later. The next tree that has those objects puts a whole copy back.
        files = self.project_files()
        self.tree(files)
        for stem in packs(self.store):
            pack = self.store / (stem + ".pack")
            pack.chmod(0o644)
            pack.write_bytes(pack.read_bytes()[:-100])
        project, receipt = self.tree(files)
        self.assertEqual(loose(project), [receipt["baseline_commit"]])
        self.assertEqual(git(project, "fsck", "--strict").returncode, 0)
        self.assertEqual(len(packs(self.store)), 2)
        for stem in packs(self.store):
            self.assertTrue(intact(self.store, stem), stem)
        again, receipt = self.tree(files)
        self.assertEqual(packs(again / ".git" / "objects" / "pack"), packs(self.store))
        self.assertEqual(git(again, "fsck", "--strict").returncode, 0)

    def test_half_written_store_files_are_cleared_before_use(self):
        # Catches a store left by a stopped process (a pack without its index, a temporary) being used or kept.
        files = self.project_files()
        self.tree(files)
        for stem in packs(self.store):
            (self.store / (stem + ".idx")).unlink()
        (self.store / ".tmp-left").write_bytes(b"partial")
        project, receipt = self.tree(files)
        self.assertFalse((self.store / ".tmp-left").exists())
        names = sorted(path.name for path in self.store.iterdir())
        self.assertEqual(len(names), 5)  # The two packs written again, one with its reverse index.
        for stem in packs(self.store):
            self.assertTrue(intact(self.store, stem), stem)
        self.assertEqual(loose(project), [receipt["baseline_commit"]])
        self.assertEqual(git(project, "fsck", "--strict").returncode, 0)
        self.assertEqual(git(project, "status", "--porcelain").stdout, "")

    def test_without_a_store_a_tree_is_made_as_before(self):
        # Catches the store becoming required: a caller that names none still gets a whole repository.
        source, manifest = self.export(self.project_files())
        receipt = prepare_workspace(self.root / "trees" / "plain", source, manifest)
        project = Path(receipt["project"])
        self.assertEqual(git(project, "status", "--porcelain").stdout, "")
        self.assertEqual(git(project, "fsck", "--strict").returncode, 0)
        self.assertFalse((self.root / "native-baseline-packs").exists())


class GitRunTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        self.addCleanup(self.temporary.cleanup)
        _git(self.root, "init", "-q")

    def test_git_past_its_time_is_a_baseline_failure_not_a_crash(self):
        # Catches subprocess.TimeoutExpired escaping preparation (a large project's git add once did).
        started = time.monotonic()
        with self.assertRaises(NativeWorkspaceError) as raised:
            _git(self.root, "-c", "alias.wait=!sleep 5", "wait", seconds=0.5)
        self.assertEqual(raised.exception.code, "native_baseline_failed")
        self.assertLess(time.monotonic() - started, 3)

    def test_a_cancelled_preparation_stops_its_git(self):
        # Catches a withdrawn call waiting for git add over a whole large project to finish.
        started = time.monotonic()
        with self.assertRaises(NativeWorkspaceError) as raised:
            _git(self.root, "-c", "alias.wait=!sleep 5", "wait", seconds=60, cancelled=lambda: True)
        self.assertEqual(raised.exception.code, "native_preparation_cancelled")
        self.assertLess(time.monotonic() - started, 3)

    def test_input_is_sent_whole(self):
        # Catches the polling loop dropping input that did not fit in one write (pack-objects reads object ids).
        raw = b"".join(b"line %d\n" % index for index in range(200000))
        self.assertEqual(_git(self.root, "hash-object", "--stdin", input_bytes=raw).strip(), blob_id(raw))

    def test_a_large_project_gets_time_for_its_baseline(self):
        # Catches a fixed minute for git add whatever the size: 3.5GB took 144 seconds on a busy machine.
        seconds = []
        with patch("local_agent_coordinator.native_workspace._git", side_effect=lambda *a, **k: seconds.append(k["seconds"]) or "x\n"):
            from local_agent_coordinator.native_workspace import _baseline
            _baseline(self.root, 3_500_000_000, None, None)
        self.assertEqual(set(seconds), {268})


class PurgeAndUpkeepTests(StoreFixture):
    def test_deleting_a_room_deletes_its_packs_and_no_other_rooms(self):
        # Catches the room's packs staying on disk for good after the room is gone.
        other = self.root / "native-baseline-packs" / "0b1c2d3e-4f50-4617-8899-aabbccddeeff" / "sha1"
        other.mkdir(parents=True)
        (other / "kept").write_bytes(b"other room")
        self.store.mkdir(parents=True)
        (self.store / "pack-x.pack").write_bytes(b"this room")
        (self.root / "workspaces").mkdir()
        result = purge_room_files(self.root, self.root / "workspaces", ROOM)
        self.assertIn("native-baseline-packs/" + ROOM, result["removed"])
        self.assertFalse(self.packs.exists())
        self.assertEqual((other / "kept").read_bytes(), b"other room")

    def test_packs_are_never_listed_as_a_tree_and_go_only_with_the_rooms_last_tree(self):
        # Catches the cleanup taking the store for an unreferenced tree, or keeping it once no tree is left.
        self.store.mkdir(parents=True)
        tree = self.root / "native-workspaces" / ROOM / "claude" / "project"
        tree.mkdir(parents=True)
        self.assertEqual(private_trees.entries(self.root, [ROOM]), [("native-workspaces", ROOM, "claude")])
        self.assertEqual(private_trees.idle_packs(self.root, [ROOM]), [])
        shutil.rmtree(self.root / "native-workspaces" / ROOM / "claude")
        self.assertEqual(private_trees.idle_packs(self.root, [ROOM]), [ROOM])


class RoomPacksServiceTests(unittest.IsolatedAsyncioTestCase):
    """The service gives every tree of a room the room's packs, and keeps them only while a tree is left."""

    asyncSetUp = PrivateTreeServiceTests.asyncSetUp
    asyncTearDown = PrivateTreeServiceTests.asyncTearDown
    start = PrivateTreeServiceTests.start
    restart = PrivateTreeServiceTests.restart
    handler = PrivateTreeServiceTests.handler
    settle = PrivateTreeServiceTests.settle
    finished_room = PrivateTreeServiceTests.finished_room
    trees = PrivateTreeServiceTests.trees

    def packs(self, room_id):
        return self.root / "native-baseline-packs" / room_id / "sha1"

    async def test_a_rooms_trees_start_from_the_rooms_packs(self):
        # Catches a partner's tree, or a handed-over copy, compressing the project into its own .git again.
        room_id = await self.finished_room()
        stored = packs(self.packs(room_id))
        self.assertTrue(stored)
        trees = self.trees(room_id)
        self.assertEqual(sorted(trees), ["claude", "codex"])
        for project in trees.values():
            project = Path(project)
            self.assertEqual(loose(project), [git(project, "rev-parse", "HEAD").stdout.strip()])
            self.assertTrue(set(packs(project / ".git" / "objects" / "pack")) <= set(stored), project)
            self.assertEqual(git(project, "log", "--format=%s").stdout, "Private workspace baseline\n")
        receiver = self.service._prepare_partner_receiver(
            room_id, self.service._project(room_id), None, trees["codex"], [])
        project = Path(receiver["project"])
        self.assertEqual(loose(project), [receiver["baseline_commit"]])
        self.assertTrue(set(packs(project / ".git" / "objects" / "pack")) <= set(packs(self.packs(room_id))))

    async def test_a_restart_keeps_the_packs_while_a_tree_is_left_and_drops_them_after(self):
        # Catches the upkeep taking the packs while trees remain (each tree would compress again), or
        # keeping them for a room whose trees are all gone.
        room_id = await self.finished_room()
        stored = packs(self.packs(room_id))
        await self.restart()
        self.assertEqual(packs(self.packs(room_id)), stored)
        with patch.object(RoomStore, "private_tree_references", return_value=set()):
            await self.restart()
        self.assertFalse((self.root / "native-baseline-packs" / room_id).exists())
        self.assertEqual(list((self.root / private_trees.TRASH).iterdir()), [])


del PrivateTreeServiceTests  # Its tests run from their own module; only its helpers are borrowed.


if __name__ == "__main__":
    unittest.main()
