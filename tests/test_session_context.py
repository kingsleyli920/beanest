"""Each native adapter says whether a call compacted its session and how large the context became.

Real subprocesses standing in for the CLIs (as in test_native_adapters) and real
session files in the shapes the CLIs write; no model calls, no real homes.
"""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
import uuid

from local_agent_coordinator import adapters, kimi_acp, native_adapters as native, session_context
from tests import test_native_adapters as base
from tests.test_native_adapters import FINAL, SCHEMA, SESSION


def uuid7(milliseconds):
    value = (milliseconds & ((1 << 48) - 1)) << 80 | 0x7 << 76 | 0xABC << 64 | 0x2 << 62 | 0x123456789ABCDEF
    return str(uuid.UUID(int=value))


def token_count(input_tokens, output_tokens):
    return {"timestamp": "2026-12-12T00:00:00Z", "type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": {"input_tokens": 999999, "cached_input_tokens": 0, "output_tokens": 999999, "total_tokens": 1},
        "last_token_usage": {"input_tokens": input_tokens, "cached_input_tokens": input_tokens // 2,
                             "output_tokens": output_tokens, "total_tokens": input_tokens + output_tokens},
        "model_context_window": 272000}}}


COMPACTED = {"timestamp": "2026-12-12T00:00:00Z", "type": "compacted",
             "payload": {"message": "summary", "replacement_history": []}}


class StubCase(unittest.IsolatedAsyncioTestCase):
    """Borrows the stub CLI from test_native_adapters without inheriting (and rerunning) its tests."""
    setUp = base.NativeTests.setUp
    tearDown = base.NativeTests.tearDown
    make_stub = base.NativeTests.make_stub


def codex_stream(thread):
    return [{"type": "thread.started", "thread_id": thread}, {"type": "turn.started"},
            {"type": "item.completed", "item": {"id": "a1", "type": "agent_message", "text": json.dumps(FINAL)}},
            {"type": "turn.completed", "usage": {"input_tokens": 50, "cached_input_tokens": 10, "output_tokens": 5}}]


class ClaudeCompaction(StubCase):
    def claude_stream(self, *middle):
        return [{"type": "system", "subtype": "init", "session_id": SESSION}, *middle,
                {"type": "result", "subtype": "success", "session_id": SESSION, "structured_output": FINAL,
                 "usage": {"input_tokens": 3}}]

    async def test_claude_reports_a_compact_boundary_and_its_absence(self):
        # Catches a compaction going unnoticed, after which the host would refer to rules the summary dropped.
        boundary = {"type": "system", "subtype": "compact_boundary", "session_id": SESSION,
                    "compact_metadata": {"trigger": "auto", "pre_tokens": 180000}}
        for middle, expected in (((boundary,), True), ((), False)):
            with self.make_stub(self.claude_stream(*middle), agent="claude"):
                result = await native.invoke_native("claude", "hello", self.root, permission="full_access",
                                                    response_schema=SCHEMA)
            self.assertEqual((result["status"], result["context_compacted"]), ("completed", expected))


class CodexRollout(StubCase):
    def rollout_path(self, home, thread):
        day = time.strftime("%Y/%m/%d", time.gmtime(int(uuid.UUID(thread).int >> 80) / 1000))
        folder = home / "sessions" / day
        folder.mkdir(parents=True, exist_ok=True)
        return folder / ("rollout-2026-12-12T00-00-00-" + thread + ".jsonl")

    def appending(self, path, rows):
        """Stub code that appends rows to the rollout while the call runs, as Codex does."""
        lines = "".join(json.dumps(row) + "\n" for row in rows)
        return f"open({str(path)!r}, 'a').write({lines!r})"

    async def test_a_resumed_thread_reads_only_what_this_call_appended(self):
        # Catches an earlier compaction counting against a later call, and a size taken from the running total.
        home = self.root / "codex-home"
        thread = uuid7(int(time.time() * 1000))
        path = self.rollout_path(home, thread)
        path.write_text(json.dumps({"type": "session_meta", "payload": {}}) + "\n" + json.dumps(COMPACTED) + "\n"
                        + json.dumps(token_count(200000, 900)) + "\n")
        with adapters.account_home("codex", str(home)):
            with self.make_stub(codex_stream(thread), before=self.appending(path, [token_count(41000, 300),
                                                                                   token_count(42500, 700)])):
                result = await native.invoke_native("codex", "hello", self.root, session_id=thread,
                                                    permission="full_access", response_schema=SCHEMA)
        self.assertEqual(result["status"], "completed")
        self.assertEqual((result["context_compacted"], result["context_tokens"]), (False, 43200))

    async def test_a_call_that_compacted_says_so(self):
        home = self.root / "codex-home"
        thread = uuid7(int(time.time() * 1000))
        path = self.rollout_path(home, thread)
        path.write_text(json.dumps(token_count(150000, 500)) + "\n")
        with adapters.account_home("codex", str(home)):
            with self.make_stub(codex_stream(thread), before=self.appending(path, [token_count(240000, 100), COMPACTED,
                                                                                   token_count(30000, 400)])):
                result = await native.invoke_native("codex", "hello", self.root, session_id=thread,
                                                    permission="full_access", response_schema=SCHEMA)
        self.assertEqual((result["context_compacted"], result["context_tokens"]), (True, 30400))

    async def test_a_new_thread_reads_its_whole_rollout(self):
        home = self.root / "codex-home"
        thread = uuid7(int(time.time() * 1000))
        path = self.rollout_path(home, thread)
        with adapters.account_home("codex", str(home)):
            with self.make_stub(codex_stream(thread), before=self.appending(path, [token_count(12000, 200)])):
                result = await native.invoke_native("codex", "hello", self.root, permission="full_access",
                                                    response_schema=SCHEMA)
        self.assertEqual((result["context_compacted"], result["context_tokens"]), (False, 12200))

    async def test_a_resumed_thread_without_its_rollout_stays_unknown(self):
        # Catches "no compaction seen" being claimed when nothing could be read.
        home = self.root / "codex-home"
        thread = uuid7(int(time.time() * 1000))
        with adapters.account_home("codex", str(home)):
            with self.make_stub(codex_stream(thread)):
                result = await native.invoke_native("codex", "hello", self.root, session_id=thread,
                                                    permission="full_access", response_schema=SCHEMA)
        self.assertEqual(result["status"], "completed")
        self.assertNotIn("context_compacted", result)
        self.assertNotIn("context_tokens", result)


class KimiWire(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "wire.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rows, mode="w"):
        with open(self.path, mode) as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")

    def usage(self, other, read, output):
        return {"type": "usage.record", "usage": {"inputOther": other, "output": output, "inputCacheRead": read,
                                                  "inputCacheCreation": 0}, "usageScope": "turn"}

    def test_only_the_appended_records_count(self):
        # Catches a compaction from an earlier call, or a sum of all calls, being read as this call's.
        self.write([{"type": "full_compaction.begin"}, {"type": "full_compaction.complete"}, self.usage(9000, 100000, 50)])
        before = kimi_acp.wire_offset(self.path)
        self.write([{"type": "turn.prompt"}, self.usage(3000, 40000, 20), self.usage(500, 43000, 80)], mode="a")
        self.assertEqual(kimi_acp.turn_context(self.path, before), {"compacted": False, "context_tokens": 43580})

    def test_a_compaction_in_this_call_is_reported(self):
        self.write([self.usage(1, 1, 1)])
        before = kimi_acp.wire_offset(self.path)
        self.write([{"type": "llm.request", "kind": "compaction"}, {"type": "context.apply_compaction"},
                    self.usage(2000, 8000, 10)], mode="a")
        self.assertEqual(kimi_acp.turn_context(self.path, before), {"compacted": True, "context_tokens": 10010})

    def test_a_replaced_file_is_unknown(self):
        self.write([self.usage(1, 1, 1)])
        before = kimi_acp.wire_offset(self.path)
        # Renamed, not deleted: a freed inode may be handed to the new file, which then looks like the old one.
        os.rename(self.path, str(self.path) + ".old")
        self.write([self.usage(5, 5, 5)])
        self.assertIsNone(kimi_acp.turn_context(self.path, before))


class RolloutLookup(unittest.TestCase):
    def test_only_a_uuid7_thread_with_exactly_one_rollout_is_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.assertIsNone(session_context.codex_rollout(home, SESSION))  # a UUIDv4 names no dated folder
            thread = uuid7(int(time.time() * 1000))
            self.assertIsNone(session_context.codex_rollout(home, thread))
            path = CodexRollout.rollout_path(None, home, thread)
            path.write_text("")
            self.assertEqual(session_context.codex_rollout(home, thread), path)


if __name__ == "__main__":
    unittest.main()
