"""A partner's session ends at its milestones, never at a size.

Real SQLite, real private trees and the service's own job loop; only the CLI is a
test double. The double writes the session log each CLI keeps where that CLI
keeps it (under a HOME of the test's own), so the pointer to the earlier
session's log is found the way the product finds it. The last class runs a real
child process standing in for Claude Code to see the --add-dir it is given.
"""
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time
import unittest
from unittest.mock import patch
import uuid

from local_agent_coordinator import native_adapters, round_handoff
from tests import test_native_adapters as adapter_tests
from tests import test_native_room_service as native

native_reply = native.native_reply
RECORD = {"goal": "Change both values.", "done": ["T1.py holds VALUE = 2"], "decisions": ["Notes stay untouched"],
          "unverified": ["Nobody ran the engine"], "key_files": ["T1.py"]}
BROKEN = {"goal": "Missing every list."}
TINY = {"input_tokens": 3, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "output_tokens": 1}
SAME = "[Same as earlier in this session"
LOG_SENTENCE = "context.earlier_session_log is your CLI's own log of the session before this one"


def claude_log(home, cwd, session_id):
    # Claude Code's own layout: projects/<working directory, each other character a dash>/<session>.jsonl
    return home / ".claude" / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(cwd)) / (session_id + ".jsonl")


def uuid7():
    # uuid.uuid7 exists only from Python 3.14; the project runs on 3.12 too. Time in the top 48 bits,
    # version 7, variant 2, the rest random so every thread id differs.
    random = uuid.uuid4().int
    value = (int(time.time() * 1000) & ((1 << 48) - 1)) << 80 | 0x7 << 76 | (random >> 64 & 0xFFF) << 64 | 0x2 << 62 | random & ((1 << 62) - 1)
    return str(uuid.UUID(int=value))


def codex_log(home, session_id):
    # Codex's own layout: sessions/YYYY/MM/DD/rollout-<time>-<thread id>.jsonl, the day from the UUIDv7.
    moment = datetime.fromtimestamp((uuid.UUID(session_id).int >> 80) / 1000, timezone.utc)
    return (home / ".codex" / "sessions" / moment.strftime("%Y/%m/%d")
            / ("rollout-" + moment.strftime("%Y-%m-%dT%H-%M-%S") + "-" + session_id + ".jsonl"))


class Milestones(unittest.IsolatedAsyncioTestCase):
    create = native.NativeRoomServiceTests.create
    settle = native.NativeRoomServiceTests.settle

    async def asyncSetUp(self):
        await native.NativeRoomServiceTests.asyncSetUp(self)
        self.home = self.root / "home"
        self.home.mkdir()
        self.environment = patch.dict(os.environ, {"HOME": str(self.home)})
        self.environment.start()
        native.planned_owners(self.service)
        self.fake.handler = self.handler
        self.task_ids = ["T1", "T2"]
        self.records = {"T1": RECORD}       # task -> the handoff its complete carries (Claude only)
        self.reject_once = set()            # tasks whose first review asks for changes
        self.help_once = set()              # tasks whose first work call asks the other partner for help
        self.made = []                      # (agent, phase, task, session given, session made), in call order
        self.uncompacted = True             # the CLI reports its session kept every rule word for word
        invoke = self.service.native_invoke

        async def cli(agent, prompt, cwd, session_id=None, **options):
            result = await invoke(agent, prompt, cwd, session_id=session_id, **options)
            context = json.loads(prompt.split("CONTEXT DATA:\n", 1)[1])
            if agent == "codex" and session_id is None:
                result["session_id"] = uuid7()  # a Codex thread id is a UUIDv7
            made = result["session_id"]
            log = (claude_log(self.home, Path(cwd).resolve(), made) if agent == "claude" else codex_log(self.home, made))
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("a") as handle:
                handle.write(json.dumps({"type": "turn", "phase": context["job"]["job_phase"]}) + "\n")
            # What each real CLI reports: no compaction, and a small context. No decision may read the size.
            if self.uncompacted:
                result["context_compacted"] = False
            result["usage"] = TINY
            self.made.append((agent, context["job"]["job_phase"], (context.get("task") or {}).get("id"), session_id, made))
            return result
        self.service.native_invoke = cli

    async def asyncTearDown(self):
        try:
            await native.NativeRoomServiceTests.asyncTearDown(self)
        finally:
            self.environment.stop()

    def handler(self, agent, context, cwd):
        phase, board, task = context["job"]["job_phase"], context["team"], context["task"]
        if phase in {"plan", "coordinate"}:
            commands = []
            if not board["tasks"] and agent == board["plan_author"]:
                for index, task_id in enumerate(self.task_ids):
                    commands += [native.proposal(task_id, paths=[f"{task_id}.py"], capability="python",
                                                 dependencies=self.task_ids[:index][-1:]), {"type": "claim", "task_id": task_id}]
            if board["tasks"] or commands:
                commands.append({"type": "plan_ready"})
            return native_reply(context, commands)
        if phase == "user":
            return native_reply(context, [])
        if phase == "work":
            if task["id"] in self.help_once:
                self.help_once.discard(task["id"])
                return native_reply(context, [{"type": "request_help", "task_id": task["id"], "to": "codex" if agent == "claude" else "claude",
                                               "capability": "python", "text": "Which value does the engine read?"}])
            (cwd / f"{task['id']}.py").write_text("VALUE = 2\n")
            reply = native_reply(context, [{"type": "complete", "task_id": task["id"], "result": "Updated the file."}])
            if agent == "claude" and task["id"] in self.records:
                reply["commands"][0]["handoff"] = self.records[task["id"]]
            return reply
        if phase == "help":
            return native_reply(context, [])
        if phase == "review":
            verdict = "changes_requested" if task["id"] in self.reject_once else "accept"
            self.reject_once.discard(task["id"])
            return native_reply(context, [{"type": "review", "task_id": task["id"], "verdict": verdict, "reason": "Read the exact tree."}])
        if phase == "checkpoint":
            return native_reply(context, [{"type": "checkpoint", "decision": "complete", "summary": "All done.", "next_goal": None,
                                           "scope_reference": context["objective"]["scope_reference"], "question": None}])
        if phase == "checkpoint_review":
            return native_reply(context, [{"type": "checkpoint_review", "verdict": "accept", "reason": "Goal and delivery compared.",
                                           "proposal_digest": context["objective"]["checkpoint_proposal"]["proposal_digest"]}])
        self.fail(phase)

    async def run_room(self, participants=None):
        self.service.store.parallel_limits = lambda: {"claude": 3, "codex": 3}  # a fresh session reviews when one partner is alone
        if participants and "claude" not in participants:
            created = await self.service.create_room(
                "Update the existing value and preserve notes.", participants[0], str(uuid.uuid4()), mode="native_project",
                project_id=self.registration["project"]["id"], participants=participants, work_mode="build",
                runtime_settings={"permission": "full_access", "members": {}}, execution_policy={"mode": "autonomous"})
        else:
            created = await self.create(participants=participants)
        await self.settle()
        state = await self.service.read_room(created["room"]["id"])
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        return state

    def calls(self, agent, phase, task_id=None):
        return [call for call in self.fake.calls if call["agent"] == agent and call["context"]["job"]["job_phase"] == phase
                and (task_id is None or (call["context"].get("task") or {}).get("id") == task_id)]

    def made_by(self, agent, phase, task_id=None):
        return [made for who, kind, task, _, made in self.made if who == agent and kind == phase and (task_id is None or task == task_id)]

    def events(self, state, kind, provider=None):
        return [event for event in state["events"] if event["kind"] == kind and (provider is None or event.get("provider") == provider)]


class TaskMilestone(Milestones):
    async def test_a_finished_task_sends_the_next_one_to_a_new_session_with_its_record_and_the_old_log(self):
        # Catches the next task resuming the session that finished T1, its record or the old session's log
        # missing from the new session, and any size gating the move: every call here reports 4 tokens.
        state = await self.run_room()
        first_session = self.made_by("claude", "plan")[0]
        work_t1, work_t2 = self.calls("claude", "work", "T1")[0], self.calls("claude", "work", "T2")[0]
        self.assertEqual(work_t1["session_id"], first_session, "planning is no milestone: T1 goes on in the plan's session")
        self.assertIsNone(work_t2["session_id"], "T2 must start a new session, not resume the one that did T1")
        self.assertEqual(work_t2["context"]["round_handoff"], {"source_run_id": state["current_run"]["id"], **RECORD})
        old_log = str(claude_log(self.home, work_t1["cwd"].resolve(), first_session))
        self.assertEqual(work_t2["context"].get("earlier_session_log"), old_log)
        self.assertEqual(work_t2.get("earlier_session_log"), Path(old_log), "the transport gets it, so Claude can be let in")
        self.assertIn(LOG_SENTENCE, work_t2["prompt"])
        self.assertIn("search it for a path, command or phrase", work_t2["prompt"])
        self.assertIn("check it against the repository's current state", work_t2["prompt"])
        rotated = self.events(state, "partner_session_rotated", "claude")
        recorded = self.events(state, "task_handoff_recorded", "claude")
        self.assertEqual([(event["scope"], event["previous_session_id"], event["handoff_seq"]) for event in rotated],
                         [("task", first_session, recorded[0]["seq"])])
        self.assertNotIn("context_tokens", rotated[0], "no size is part of the decision")
        self.assertEqual(recorded[0]["handoff"], RECORD)
        # The new session's later calls resume it, keep the log pointer and are not sent the record again.
        checkpoint = self.calls("claude", "checkpoint")[0]
        self.assertEqual(checkpoint["session_id"], self.made_by("claude", "work", "T2")[0])
        self.assertEqual(checkpoint["context"].get("earlier_session_log"), old_log)
        self.assertNotIn("round_handoff", checkpoint["context"])
        for call in self.fake.calls:
            self.assertNotIn("handoff_requested", call["context"])

    async def test_every_claude_call_that_can_end_a_task_or_round_is_asked_for_the_record(self):
        # Catches the record still being asked only of a session judged large, missing from an accepting
        # review (a self-check here), or asked of planning, which is no milestone. Every call gets its rules in
        # full here, so a rule a resumed session already holds is not shown as a mark instead.
        self.uncompacted = False
        await self.run_room(participants=["claude"])
        asked = {call["context"]["job"]["job_phase"] for call in self.fake.calls if "fill handoff" in call["prompt"]}
        self.assertEqual(asked, {"work", "review", "checkpoint"})
        self.assertTrue(all("fill handoff" in call["prompt"] for call in self.fake.calls
                            if call["context"]["job"]["job_phase"] in {"work", "review", "checkpoint"}))

    async def test_rework_help_and_another_review_of_the_same_task_stay_in_the_session_that_did_it(self):
        # Catches a session moving inside one task: the help answer resumed by a session that never asked,
        # rework done by one that never saw the review, a second review by one that never saw the first.
        self.help_once, self.reject_once = {"T2"}, {"T2"}
        state = await self.run_room()
        t2_session = self.made_by("claude", "work", "T2")[0]
        works = self.calls("claude", "work", "T2")
        self.assertEqual(len(works), 3, "asks for help, resumes with the answer, reworks after the review")
        self.assertIsNone(works[0]["session_id"], "T2 itself starts a new session")
        self.assertEqual([call["session_id"] for call in works[1:]], [t2_session, t2_session])
        self.assertTrue(all("round_handoff" not in call["context"] for call in works[1:]))
        help_session = self.made_by("codex", "help", "T2")[0]
        reviews = self.calls("codex", "review", "T2")
        self.assertEqual([call["session_id"] for call in reviews], [help_session, help_session])
        self.assertEqual(sorted((event["provider"], event["scope"]) for event in self.events(state, "partner_session_rotated")),
                         [("claude", "task"), ("codex", "task")])

    async def test_a_null_or_malformed_record_still_moves_on_with_one_the_host_writes(self):
        # Catches a missing record keeping the session (the old rule), stopping the room, costing a
        # correction call, or the broken record reaching the new session.
        for value, invalid in ((None, 0), (BROKEN, 1)):
            with self.subTest(record=value):
                await self.asyncTearDown()
                await self.asyncSetUp()
                self.records = {"T1": value}
                state = await self.run_room()
                work_t2 = self.calls("claude", "work", "T2")[0]
                self.assertIsNone(work_t2["session_id"])
                record = work_t2["context"]["round_handoff"]
                self.assertEqual(record["unverified"], [round_handoff.HOST_HANDOFF_NOTE])
                self.assertEqual(record["done"], ['T1 "Deliver T1" (accepted): Updated the file.'])
                self.assertEqual(record["key_files"], ["T1.py"])
                self.assertEqual(len(self.events(state, "round_handoff_invalid")), invalid)
                self.assertEqual(self.events(state, "format_correction_queued"), [])
                rotated = self.events(state, "partner_session_rotated", "claude")
                self.assertEqual([(event["scope"], event.get("written_by")) for event in rotated], [("task", "host")])

    async def test_a_partner_without_a_handoff_field_moves_on_with_a_record_the_host_writes(self):
        # Catches the host-written path missing a boundary for Codex, whose reply has no handoff field,
        # or its new session not being told where its old rollout is.
        state = await self.run_room(participants=["codex"])
        first, second = self.calls("codex", "work", "T1")[0], self.calls("codex", "work", "T2")[0]
        review = self.calls("codex", "review", "T1")[0]
        self.assertIsNone(review["session_id"], "the author's session never reviews its own result")
        self.assertIsNone(second["session_id"])
        self.assertEqual(second["context"]["round_handoff"]["unverified"], [round_handoff.HOST_HANDOFF_NOTE])
        self.assertEqual(second["context"].get("earlier_session_log"), str(codex_log(self.home, first["session_id"])))
        self.assertFalse(any("fill handoff" in call["prompt"] for call in self.fake.calls))
        # The author's session before T2, and its reviewing session before T2's review.
        self.assertEqual([(event["provider"], event["scope"], event.get("written_by")) for event in self.events(state, "partner_session_rotated")],
                         [("codex", "task", "host"), ("codex~x2", "task", "host")])

    async def test_a_new_session_gets_the_rules_in_full_and_then_marks_them_again(self):
        # Catches a new session being sent "[Same as earlier in this session]" marks for rules it never saw.
        await self.run_room()
        work_t1, work_t2 = self.calls("claude", "work", "T1")[0], self.calls("claude", "work", "T2")[0]
        self.assertIn(SAME, work_t1["prompt"], "precondition: a resumed session is sent marks")
        self.assertNotIn(SAME, work_t2["prompt"])
        self.assertIn(SAME, self.calls("claude", "checkpoint")[0]["prompt"], "the new session's own rules count from here")

    async def test_the_new_session_learns_of_calls_its_record_does_not_cover(self):
        # Catches a record written before a later call of the same session (here a reply to the user that
        # came in while T1 was under review) being handed over as if it were that session's last word.
        handler, sent = self.handler, []

        async def with_message(agent, context, cwd):
            if agent == "codex" and context["job"]["job_phase"] == "review" and not sent:
                sent.append(await self.service.send_message(self.room_id, "Keep the notes as they are.", "claude", str(uuid.uuid4())))
            return handler(agent, context, cwd)
        self.fake.handler = with_message
        created = await self.create()
        self.room_id = created["room"]["id"]
        await self.settle()
        state = await self.service.read_room(self.room_id)
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        reply = self.calls("claude", "user")[0]
        self.assertEqual(reply["session_id"], self.made_by("claude", "work", "T1")[0], "a reply to the user is no boundary")
        moved = self.calls("claude", "work", "T2")[0]
        self.assertIsNone(moved["session_id"])
        self.assertEqual(moved["context"]["round_handoff"]["unverified"], [
            "Nobody ran the engine",
            "The earlier session wrote this record before these later calls, which it does not cover: a reply to the "
            "user. What they did is in that session's own log where context.earlier_session_log names one."])
        self.assertEqual(moved["context"]["round_handoff"]["done"], RECORD["done"])


class RoundMilestone(Milestones):
    async def test_the_next_rounds_first_call_starts_a_new_session_with_the_checkpoint_record(self):
        # Catches a new round resuming the session that closed the last one, or the checkpoint's record
        # not reaching it, at any size: every call reports 4 tokens.
        self.task_ids, self.records = ["T1"], {}
        handler = self.handler

        def with_round_record(agent, context, cwd):
            reply = handler(agent, context, cwd)
            if context["job"]["job_phase"] == "checkpoint":
                reply["commands"][0]["handoff"] = RECORD
            return reply
        self.fake.handler = with_round_record
        created = await self.create()
        await self.settle()
        room_id = created["room"]["id"]
        first = await self.service.read_room(room_id)
        closing = self.made_by("claude", "checkpoint")[-1]
        await self.service.send_message(room_id, "Change the value again.", "all", str(uuid.uuid4()), intent="continue",
                                        binding=first["continuation"]["binding"])
        await self.settle()
        final = await self.service.read_room(room_id)
        self.assertEqual(final["objective"]["status"], "complete", final["team"])
        claude_calls = [call for call in self.fake.calls if call["agent"] == "claude"]
        rotated = self.events(final, "partner_session_rotated", "claude")
        self.assertEqual([(event["scope"], event["previous_session_id"]) for event in rotated], [("round", closing)])
        start = next(call for call in claude_calls if call["context"].get("round_handoff"))
        self.assertIsNone(start["session_id"])
        self.assertEqual(start["context"]["round_handoff"], {"source_run_id": first["current_run"]["id"], **RECORD})
        self.assertEqual(start["context"].get("earlier_session_log"), str(claude_log(self.home, start["cwd"].resolve(), closing)))


class EarlierLogReachesClaude(unittest.IsolatedAsyncioTestCase):
    """A real child process standing in for Claude Code; nothing here reaches a model."""
    setUp = adapter_tests.NativeTests.setUp
    tearDown = adapter_tests.NativeTests.tearDown
    make_stub = adapter_tests.NativeTests.make_stub

    async def test_claude_may_read_the_folder_of_the_earlier_sessions_log(self):
        # Catches the pointer naming a file Claude Code's file tools refuse to open: outside its working
        # directories it reads only in bypassPermissions, so the log's folder is added like the context file's.
        calls, logs = self.root / "calls" / "job-1", self.root / "projects" / "-work"
        calls.mkdir(parents=True)
        logs.mkdir(parents=True)
        (calls / "context.json").write_text("{}")
        (logs / "old.jsonl").write_text("{}\n")
        out = self.root / "seen"
        write = f"open({str(out)!r}, 'w').write(json.dumps(sys.argv[1:]))"
        with self.make_stub([], agent="claude", before=write):
            await asyncio.wait_for(native_adapters.invoke_native(
                "claude", "hello", self.root, permission="read_only", context_file=calls / "context.json",
                earlier_session_log=logs / "old.jsonl"), 10)
        argv = json.loads(out.read_text())
        index = argv.index("--add-dir")
        self.assertEqual(argv[index + 1:index + 3], [str(calls), str(logs)])
        self.assertTrue(argv[index + 3].startswith("--"), "a flag ends the directory list")
        with self.make_stub([], agent="claude", before=write):
            await asyncio.wait_for(native_adapters.invoke_native("claude", "hello", self.root, permission="plan"), 10)
        self.assertNotIn("--add-dir", json.loads(out.read_text()))


if __name__ == "__main__":
    unittest.main()
