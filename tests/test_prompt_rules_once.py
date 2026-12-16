"""A resumed native session gets the standing rules once, not on every call.

Real SQLite rooms and the real room service; only the native transport is
synthetic. It answers like the partners' CLIs do, including whether the call
compacted the session (context_compacted), which is what decides whether the
session still holds the rules word for word.
"""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from local_agent_coordinator import room_prompts, room_service
from tests import test_native_room_service as native

SAME = "Rules: the same as given earlier in this session."
CORE_OPENING = "This is a shared group conversation, not a private channel."
CHECKPOINT_OPENING = "This is a bounded read-only objective checkpoint, not plan/work/review."


class ReportingTransport(native.NativeTransport):
    """The fake partner, also saying whether each call compacted its session.

    compacted: (agent, phase) pairs whose call reports a compaction.
    report: False makes every call say nothing about it, like an adapter that cannot tell.
    """

    def __init__(self):
        super().__init__()
        self.compacted = set()
        self.report = True

    async def __call__(self, agent, prompt, cwd, session_id=None, timeout=None, **options):
        result = await super().__call__(agent, prompt, cwd, session_id=session_id, timeout=timeout, **options)
        if not self.report:
            return result
        phase = self.calls[-1]["context"]["job"]["job_phase"]
        return {**result, "context_compacted": (agent, phase) in self.compacted}


def rules(call):
    return call["prompt"].split("CONTEXT DATA:\n", 1)[0]


class RulesOnceTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = native.NativeRoomServiceTests.asyncTearDown
    handler = native.NativeRoomServiceTests.handler
    create = native.NativeRoomServiceTests.create
    settle = native.NativeRoomServiceTests.settle

    async def asyncSetUp(self):
        await native.NativeRoomServiceTests.asyncSetUp(self)
        self.fake = ReportingTransport()
        self.fake.handler = self.handler
        self.service.native_invoke = self.fake

    async def run_room(self):
        await self.create()
        await self.settle()
        calls = {(call["agent"], call["context"]["job"]["job_phase"]): call for call in self.fake.calls}
        # The default room: both plan in new sessions, then every later call resumes its partner's session.
        # Work starts on the author's list without anyone confirming it, so codex's next call is its review.
        self.assertEqual(sorted(calls), [("claude", "checkpoint"), ("claude", "plan"), ("claude", "work"),
                                         ("codex", "checkpoint_review"), ("codex", "plan"), ("codex", "review")])
        self.assertEqual([key for key, call in calls.items() if call["session_id"] is None],
                         [key for key in calls if key[1] == "plan"])
        return calls

    async def test_a_resumed_session_gets_a_reference_instead_of_the_rules_it_already_holds(self):
        # Catches the measured cost: every call of a resumed session carried ~22,000 characters of
        # unchanged rules, which also piled up in the session's own context call after call.
        calls = await self.run_room()
        for key in (("claude", "plan"), ("codex", "plan")):
            text = rules(calls[key])
            self.assertNotIn(SAME, text, key)
            for block in (room_prompts.ALLOCATE_INSTRUCTION, room_prompts.MID_RUN_ADJUSTMENT_INSTRUCTION,
                          room_prompts.EXTEND_INSTRUCTION, room_prompts._BLOCK_PROTOCOL):
                self.assertIn(block, text, key)
        for key in (("claude", "work"), ("codex", "review")):
            text = rules(calls[key])
            self.assertTrue(text.startswith(SAME), key)
            self.assertIn('[Same as earlier in this session: the rules opening "' + CORE_OPENING, text, key)
            for block in (room_prompts.ALLOCATE_INSTRUCTION, room_prompts.MID_RUN_ADJUSTMENT_INSTRUCTION,
                          room_prompts.EXTEND_INSTRUCTION, room_prompts._BLOCK_PROTOCOL):
                self.assertNotIn(block, text, key)
        # What this call alone needs is still written out: its phase and the commands it may send.
        self.assertIn("This job_phase is work. The only command types allowed now are propose, complete, block, "
                      "request_help, adjust, extend, allocate. ", rules(calls[("claude", "work")]))
        self.assertIn("Follow only this phase's supplied JSON schema", rules(calls[("codex", "review")]))
        self.assertIn(room_prompts.NATIVE_PROGRESS_INSTRUCTION, rules(calls[("claude", "work")]))
        self.assertEqual(calls[("claude", "work")]["context"]["job"]["job_phase"], "work")
        self.assertEqual(calls[("claude", "work")]["context"]["task"]["id"], "T1")
        # A block this session never got goes out in full the first time it applies, and only then.
        self.assertIn(CHECKPOINT_OPENING, rules(calls[("claude", "checkpoint")]))
        self.assertIn(CHECKPOINT_OPENING, rules(calls[("codex", "checkpoint_review")]))
        self.assertNotIn('the rules opening "' + CHECKPOINT_OPENING, rules(calls[("codex", "checkpoint_review")]))
        # Same scenario, characters of rule text before CONTEXT DATA. Before this change the resumed calls
        # carried the full rules: 23,913 (claude work), 22,079 (codex review); measured after it: 3,167
        # (its first work call adds the progress and inbox rules), 1,333. Since a finished task ends the
        # session, Claude's work and review calls also ask for the record (TASK_HANDOFF_INSTRUCTION, 1,083
        # characters, in full once per session): claude work measured 4,387.
        sizes = {key: len(rules(calls[key])) for key in (("claude", "work"), ("codex", "review"))}
        self.assertLess(sizes[("claude", "work")], 4_600, sizes)
        self.assertLess(sizes[("codex", "review")], 3_500, sizes)
        self.assertGreater(len(rules(calls[("codex", "plan")])), 20_000)
        # Whole prompts, same scenario. Before: claude work 33,057 characters; the resumed calls with full
        # rules ran to about 33,000-35,000 characters each. Measured after: claude work about 11,400, the four
        # resumed calls (claude work, codex review, claude checkpoint, codex checkpoint_review) about 56,000
        # together (the plans run side by side, so which finished calls each one sees varies a little).
        # The two plans are new sessions: unchanged.
        self.assertLess(len(calls[("claude", "work")]["prompt"]), 13_000)
        resumed = [key for key, call in calls.items() if call["session_id"] is not None]
        self.assertEqual(len(resumed), 4)
        self.assertLess(sum(len(calls[key]["prompt"]) for key in resumed), 70_000)

    async def test_a_session_that_compacted_gets_the_full_rules_again(self):
        # Catches a reference pointing at rules the session's own summary has already replaced.
        self.fake.compacted = {("codex", "plan")}
        calls = await self.run_room()
        review = rules(calls[("codex", "review")])
        self.assertNotIn(SAME, review)
        self.assertIn(room_prompts.ALLOCATE_INSTRUCTION, review)
        self.assertIn(room_prompts._BLOCK_PROTOCOL, review)
        # The other partner's session did not compact and keeps its reference.
        self.assertTrue(rules(calls[("claude", "work")]).startswith(SAME))
        # The next codex call after the full resend can refer to it again.
        self.assertTrue(rules(calls[("codex", "checkpoint_review")]).startswith(SAME))

    async def test_a_partner_that_cannot_say_whether_it_compacted_gets_the_full_rules_every_time(self):
        # Catches leaving rules out on a guess: no word on compaction means no proof the rules are still there.
        self.fake.report = False
        calls = await self.run_room()
        for key, call in calls.items():
            self.assertNotIn(SAME, rules(call), key)
            self.assertIn(room_prompts.ALLOCATE_INSTRUCTION, rules(call), key)

    async def test_changed_rule_text_goes_out_in_full_to_a_session_that_holds_the_old_text(self):
        # Catches a session keeping an older wording because a reference only named the block.
        changed = room_prompts.ALLOCATE_INSTRUCTION.replace("How this round's work is split",
                                                           "How the work of this round is split")
        self.assertNotEqual(changed, room_prompts.ALLOCATE_INSTRUCTION)
        original = self.handler

        def handler(agent, context, cwd):
            if agent == "codex" and context["job"]["job_phase"] == "plan":
                # codex's plan prompt is already built: its session holds the old wording from here on.
                patcher = patch.object(room_prompts, "ALLOCATE_INSTRUCTION", changed)
                patcher.start()
                self.addCleanup(patcher.stop)
            return original(agent, context, cwd)
        self.fake.handler = handler
        calls = await self.run_room()
        review = rules(calls[("codex", "review")])
        self.assertIn(changed, review)
        self.assertNotIn('the rules opening "' + CORE_OPENING, review)
        # Blocks whose text did not change are still referred to.
        self.assertTrue(review.startswith(SAME))
        # Once the new wording went out in full, the next call refers to it.
        later = rules(calls[("codex", "checkpoint_review")])
        self.assertIn('the rules opening "' + CORE_OPENING, later)
        self.assertNotIn(changed, later)

    async def test_lists_the_session_already_received_carry_only_their_new_entries(self):
        # Catches the same messages and call records being resent on every call of a session.
        calls = await self.run_room()
        # codex's calls in this room: its plan, its review of T1, then the checkpoint review.
        plan, review, later = (calls[("codex", phase)]["context"] for phase in ("plan", "review", "checkpoint_review"))
        self.assertNotIn("sent_earlier_in_this_session", plan)
        # Both plans run side by side, so codex's may or may not have seen claude's finished call.
        self.assertEqual(review["sent_earlier_in_this_session"],
                         {key: len(plan[key]) for key in ("recent_visible_messages", "native_executions") if plan[key]})
        seen = {item["job_id"] for item in plan["native_executions"] + review["native_executions"]}
        self.assertTrue(review["native_executions"])
        self.assertTrue(all(item["job_id"] not in {entry["job_id"] for entry in plan["native_executions"]}
                            for item in review["native_executions"]))
        self.assertTrue(later["native_executions"])
        self.assertTrue(all(item["job_id"] not in seen for item in later["native_executions"]))
        self.assertEqual(later["sent_earlier_in_this_session"]["native_executions"], len(seen))
        # Together the pieces are the whole list a fresh session would get.
        whole = [item["text"] for item in plan["recent_visible_messages"] + review["recent_visible_messages"]
                 + later["recent_visible_messages"]]
        self.assertEqual(len(whole), later["sent_earlier_in_this_session"]["recent_visible_messages"]
                         + len(later["recent_visible_messages"]))
        self.assertIn("context.sent_earlier_in_this_session", rules(calls[("codex", "review")]))
        self.assertNotIn("context.sent_earlier_in_this_session", rules(calls[("codex", "plan")]))

    async def cut_off_claude_work_once(self, compacted):
        """claude's first work attempt ends with the network gone; compacted is what that attempt says (None: nothing)."""
        for name, value in (("_CONNECTION_BACKOFF_SECONDS", (0.01,) * 6), ("_CONNECTION_POLL_SECONDS", 0.01)):
            patcher = patch.object(room_service, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        looks = []
        self.service.route_available = lambda: looks.append(1) or len(looks) > 1   # offline only at the first look
        inner, cut = self.fake, []

        async def transport(agent, prompt, cwd, session_id=None, timeout=None, **options):
            before = (Path(cwd) / "main.py").read_text() if (Path(cwd) / "main.py").exists() else None
            result = await inner(agent, prompt, cwd, session_id=session_id, timeout=timeout, **options)
            if agent == "claude" and inner.calls[-1]["context"]["job"]["job_phase"] == "work" and not cut:
                cut.append(prompt)
                (Path(cwd) / "main.py").write_text(before)   # cut off before its edit landed
                result = {key: value for key, value in result.items() if key != "context_compacted"}
                result.update(status="failed", failure_code="cli_nonzero_exit", text="",
                              native_execution={**result["native_execution"], "exit_code": 1})
                if compacted is not None:
                    result["context_compacted"] = compacted
            return result
        self.service.native_invoke = transport
        calls = await self.run_room()
        attempts = [call for call in self.fake.calls if call["agent"] == "claude" and call["context"]["job"]["job_phase"] == "work"]
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[1]["session_id"], attempts[0]["session_id"])
        self.assertTrue(rules(attempts[0]).startswith(SAME))
        self.assertTrue(attempts[1]["prompt"].startswith(room_service.CONNECTION_RESTORED_NOTICE))
        return attempts, calls

    async def test_a_retry_after_an_attempt_that_may_have_compacted_carries_the_rules_in_full(self):
        # Catches a retry inside one call referring to rules the cut-off attempt may have compacted away.
        attempts, calls = await self.cut_off_claude_work_once(None)
        retry = rules(attempts[1])[len(room_service.CONNECTION_RESTORED_NOTICE):]
        self.assertNotIn(SAME, retry)
        self.assertIn(room_prompts.ALLOCATE_INSTRUCTION, retry)
        self.assertNotIn("sent_earlier_in_this_session", attempts[1]["context"])
        # The call claims nothing afterwards, so claude's next call sends everything again.
        self.assertNotIn(SAME, rules(calls[("claude", "checkpoint")]))

    async def test_a_retry_after_an_attempt_that_did_not_compact_repeats_the_same_prompt(self):
        attempts, calls = await self.cut_off_claude_work_once(False)
        self.assertEqual(attempts[1]["prompt"], room_service.CONNECTION_RESTORED_NOTICE + attempts[0]["prompt"])


if __name__ == "__main__":
    unittest.main()
