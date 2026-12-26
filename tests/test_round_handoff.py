"""Round and task handoff records, and the session moves they start. Real private trees and SQLite; only the native
transport is synthetic. A session moves at its milestones, never at a size (test_milestone_handoff)."""
import json
import unittest
from uuid import uuid4

from local_agent_coordinator import adapters, round_handoff
from local_agent_coordinator.room_response_schema import native_room_response_schema, response_schema, stable_command_shape
from local_agent_coordinator.room_service import RoomService, _response
from local_agent_coordinator.agent_registry import default_registry
from tests import test_native_room_service as native

native_reply = native.native_reply
MEMBERS = ("claude", "codex")
PHASES = ("plan", "coordinate", "work", "review", "help", "user", "checkpoint", "checkpoint_review")
HANDOFF = {"goal": "Change the value to two.", "done": ["main.py now holds VALUE = 2"],
           "decisions": ["Notes stay untouched"], "unverified": ["Nobody ran the engine"], "key_files": ["main.py"]}
USAGE = {"input_tokens": 1000, "cache_read_input_tokens": 300000, "cache_creation_input_tokens": 49000, "output_tokens": 500}


def stable_bytes(phase, can_propose=True, members=MEMBERS):
    return adapters._object_text(native_room_response_schema("claude", member_ids=members, provider="claude",
                                                             team_phase=phase, can_propose=can_propose))


def flat(**used):
    _, fields = stable_command_shape()
    return {**{field: None for field in fields}, **used}


def parse(phase, command):
    body = json.dumps({"message": "Current result.", "state": "done", "commands": [command], "base_revision": 1,
                       "files": [], "edits": [], "unchanged_paths": [], "resolved_conflicts": []})
    return _response(body, "claude", MEMBERS, project=True, team=True, native=True, native_phase=phase,
                     can_propose=True, stable_native=True)


CHECKPOINT = dict(type="checkpoint", decision="complete", summary="Done.", next_goal=None, scope_reference="goal", question=None)


class HandoffSchema(unittest.TestCase):
    def test_handoff_is_in_the_one_schema_every_phase_sends(self):
        # Catches a phase-dependent handoff field, which would rewrite the cached prompt on every phase change (#41).
        self.assertEqual({stable_bytes(phase, author) for phase in PHASES for author in (True, False)}, {stable_bytes("work")})
        item = json.loads(stable_bytes("work"))["properties"]["commands"]["items"]
        self.assertEqual(item["properties"]["handoff"]["type"], ["object", "null"])
        # Catches the handoff schema capping the partner's own record by length or count.
        handoff = item["properties"]["handoff"]["properties"]
        self.assertEqual(handoff["goal"], {"type": "string", "minLength": 1})
        self.assertEqual(handoff["done"], {"type": "array", "items": {"type": "string", "minLength": 1}})
        self.assertEqual(handoff["key_files"], {"type": "array", "items": {"type": "string", "minLength": 1}})
        self.assertIn("handoff", item["required"])

    def test_other_adapters_are_not_offered_handoff(self):
        # Catches the field leaking to Codex or Kimi per-phase schemas, whose strict parsers treat it as unknown.
        for adapter in ("codex", "kimi"):
            schema = native_room_response_schema(adapter, member_ids=MEMBERS, provider="claude", team_phase="checkpoint", can_propose=True)
            self.assertNotIn("handoff", schema["properties"]["commands"]["items"]["properties"], adapter)
            self.assertEqual(schema, response_schema(project=True, native=True, collaboration=True, member_ids=MEMBERS,
                                                     provider="claude", team_phase="checkpoint", can_propose=True))


class HandoffParsing(unittest.TestCase):
    def test_task_ending_commands_keep_handoff_and_others_drop_it_without_correction(self):
        # Catches a misplaced handoff triggering an invalid_team_commands correction call, or being lost where it is used.
        kept = parse("checkpoint", flat(**CHECKPOINT, handoff=HANDOFF))
        self.assertEqual(kept["commands"][0]["handoff"], HANDOFF)
        for phase, command in (("review", dict(type="review", task_id="T1", verdict="accept", reason="ok")),
                               ("work", dict(type="complete", task_id="T1", result="Done."))):
            self.assertEqual(parse(phase, flat(**command, handoff=HANDOFF))["commands"][0]["handoff"], HANDOFF, phase)
        dropped = parse("plan", flat(type="claim", task_id="T1", handoff=HANDOFF))
        self.assertNotIn("handoff", dropped["commands"][0])
        self.assertNotIn("handoff", parse("checkpoint", flat(**CHECKPOINT, handoff=None))["commands"][0])

    def test_normalized_handoff_keeps_any_size_and_refuses_only_bad_shapes(self):
        # Catches a long or many-item handoff being dropped, and partially trusted shapes reaching storage.
        good = {"goal": "x" * 1000, "done": ["d"] * 12, "decisions": [], "unverified": ["u" * 500], "key_files": ["f" * 240] * 24}
        self.assertEqual(round_handoff.normalized_handoff(good)["goal"], "x" * 1000)
        large = {"goal": "x" * 10_001, "done": ["d"] * 101, "decisions": ["c" * 5_001], "unverified": [],
                 "key_files": ["f" * 1_025] + ["g"] * 500}
        kept = round_handoff.normalized_handoff(large)
        self.assertEqual((len(kept["goal"]), len(kept["done"]), len(kept["decisions"][0]), len(kept["key_files"]),
                          len(kept["key_files"][0])), (10_001, 101, 5_001, 501, 1_025))
        for name, mutation in {"blank goal": {"goal": "   "}, "nul in goal": {"goal": "a\0b"},
                               "blank item": {"done": [" "]}, "wrong type": {"done": "main.py"}}.items():
            with self.subTest(name=name):
                self.assertIsNone(round_handoff.normalized_handoff({**good, **mutation}))
        missing = {key: value for key, value in good.items() if key != "key_files"}
        self.assertIsNone(round_handoff.normalized_handoff(missing))
        self.assertIsNone(round_handoff.normalized_handoff({**good, "extra": "x"}))
        self.assertIsNone(round_handoff.normalized_handoff("notes"))

    def test_context_tokens_needs_all_three_counts(self):
        # Catches a partial usage report turning into a small count recorded beside a record as its size.
        self.assertEqual(round_handoff.context_tokens({"values": USAGE}), 350000)
        self.assertIsNone(round_handoff.context_tokens({"values": {"input_tokens": 1000, "cache_read_input_tokens": 5}}))
        self.assertIsNone(round_handoff.context_tokens(None))


class IterationUsage(unittest.TestCase):
    def test_context_is_the_last_api_request_not_the_turn_total(self):
        # Catches the cumulative result.usage recorded as the context: observed real CLI output had two requests,
        # the total summed to 72612 while the last request's context was 36426.
        lines = [json.dumps(event).encode() for event in (
            {"type": "system", "subtype": "init", "session_id": "s"},
            {"type": "assistant", "session_id": "s", "message": {"role": "assistant", "usage": {"input_tokens": 2, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 36184}, "content": [{"type": "text", "text": "a"}]}},
            {"type": "assistant", "session_id": "s", "message": {"role": "assistant", "usage": {"input_tokens": 2, "cache_read_input_tokens": 36184, "cache_creation_input_tokens": 240}, "content": [{"type": "text", "text": "b"}]}},
            {"type": "result", "subtype": "success", "session_id": "s", "usage": {"input_tokens": 4, "cache_read_input_tokens": 36184, "cache_creation_input_tokens": 36424}})]
        result = adapters.parse_events("claude", lines)
        self.assertEqual(result["usage"]["cache_creation_input_tokens"], 36424)
        usage = {"values": result["usage"], "last_iteration": result["last_iteration_usage"]}
        self.assertEqual(round_handoff.context_tokens(usage), 36426)
        self.assertEqual(round_handoff.context_tokens({"values": result["usage"]}), 72612, "without an iteration count, fall back to the total")


class RoundHandoffService(unittest.IsolatedAsyncioTestCase):
    create = native.NativeRoomServiceTests.create
    settle = native.NativeRoomServiceTests.settle
    asyncTearDown = native.NativeRoomServiceTests.asyncTearDown

    async def asyncSetUp(self):
        await native.NativeRoomServiceTests.asyncSetUp(self)
        self.install_usage()
        self.fake.handler = self.handler
        self.round_handoffs = [HANDOFF]
        self.stage_decisions = {}  # objective stage -> decision for the checkpoint author
        self.reject_first_checkpoint = False
        self.written = self.proposals = 0

    def install_usage(self):
        self.checkpoint_usage = USAGE
        invoke = self.service.native_invoke
        async def with_usage(agent, prompt, cwd, session_id=None, **options):
            result = await invoke(agent, prompt, cwd, session_id=session_id, **options)
            if agent == "claude" and json.loads(prompt.split("CONTEXT DATA:\n", 1)[1])["job"]["job_phase"] == "checkpoint":
                result["usage"] = self.checkpoint_usage
            return result
        self.service.native_invoke = with_usage

    def handler(self, agent, context, cwd):
        phase, board, task = context["job"]["job_phase"], context["team"], context["task"]
        if phase in {"plan", "coordinate"}:
            commands = []
            if not board["tasks"] and agent == board["plan_author"]:
                commands += [native.proposal("T1", paths=["main.py"], capability="python"), {"type": "claim", "task_id": "T1"}]
            if board["tasks"] or commands:
                commands.append({"type": "plan_ready"})
            return native_reply(context, commands)
        if phase == "work":
            self.written += 1
            (cwd / "main.py").write_text(f"VALUE = {self.written + 1}\n")
            return native_reply(context, [{"type": "complete", "task_id": task["id"], "result": "Updated main."}])
        if phase == "review":
            return native_reply(context, [{"type": "review", "task_id": task["id"], "verdict": "accept", "reason": "Read the exact tree."}])
        objective = context["objective"]
        if phase == "checkpoint":
            self.proposals += 1
            decision = self.stage_decisions.get(objective["stage"], "complete")
            reply = native_reply(context, [{"type": "checkpoint", "decision": decision, "summary": f"Stage {objective['stage']} result {self.written} proposal {self.proposals}.",
                "next_goal": "Finish the remaining part." if decision == "continue" else None,
                "scope_reference": objective["scope_reference"], "question": None}])
            if agent == "claude":
                handoff = self.round_handoffs.pop(0) if len(self.round_handoffs) > 1 else self.round_handoffs[0]
                reply["commands"][0]["handoff"] = handoff
            return reply
        if phase == "checkpoint_review":
            verdict = "changes_requested" if self.reject_first_checkpoint else "accept"
            self.reject_first_checkpoint = False
            return native_reply(context, [{"type": "checkpoint_review", "verdict": verdict,
                "reason": "Goal and delivery compared.", "proposal_digest": objective["checkpoint_proposal"]["proposal_digest"]}])
        self.fail(phase)

    async def finished_room(self):
        created = await self.create()
        await self.settle()
        room_id = created["room"]["id"]
        state = await self.service.read_room(room_id)
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        return room_id, state

    async def follow_up(self, room_id, state):
        await self.service.send_message(room_id, "Change the value again.", "all", str(uuid4()), intent="continue",
                                        binding=state["continuation"]["binding"])
        await self.settle()
        return await self.service.read_room(room_id)

    def session(self, state, member="claude"):
        return next(item["session_id"] for item in state["members"] if item["id"] == member)

    def events(self, state, kind):
        return [event for event in state["events"] if event["kind"] == kind]

    def claude_moves(self, state):
        return [event for event in self.events(state, "partner_session_rotated") if event["provider"] == "claude"]

    def claude_calls(self, phase=None):
        return [call for call in self.fake.calls if call["agent"] == "claude" and (phase is None or call["context"]["job"]["job_phase"] == phase)]

    async def test_followup_moves_the_author_to_a_new_session_with_the_handoff(self):
        # Catches the whole chain breaking: recording, rotation, a first-registration refusal on the new session, or a lost handoff.
        self.stage_decisions = {1: "continue"}
        self.round_handoffs = [HANDOFF]
        room_id, first = await self.finished_room()
        old = self.session(first)
        self.assertEqual(first["objective"]["next_step"]["decision"], "complete")
        recorded = self.events(first, "round_handoff_recorded")[-1]
        self.assertEqual(recorded["handoff"], HANDOFF)
        self.assertEqual(recorded["context_tokens"], 350000)
        self.assertEqual((await self.service.read_room_state(room_id))["latest_round_handoff"]["handoff"], HANDOFF)
        before = len(self.claude_calls())
        self.stage_decisions = {1: "continue"}
        final = await self.follow_up(room_id, first)
        self.assertEqual(final["objective"]["status"], "complete", final["team"])
        rotated = [event for event in self.events(final, "partner_session_rotated") if event["seq"] > recorded["seq"]]
        # The follow-up's assessment checkpoint decides to continue, which opens a new stage: Claude's
        # assessment was a milestone, so it moves again; Codex's new session has finished nothing yet.
        self.assertEqual([(event["provider"], event["scope"]) for event in rotated],
                         [("claude", "round"), ("codex", "round"), ("claude", "round")])
        self.assertTrue(all("context_tokens" not in event for event in rotated), "no size is part of the decision")
        self.assertNotEqual(self.session(final), old)
        self.assertIsNotNone(self.session(final))
        records = self.service.store.native_session_cleanup_records(room_id)
        self.assertIn(old, {record["session_id"] for record in records}, "the old session must stay cleanable")
        self.assertIn(self.session(final), {record["session_id"] for record in records})
        new_calls = self.claude_calls()[before:]
        self.assertIsNone(new_calls[0]["session_id"], "the first call of the round starts fresh")
        self.assertEqual(new_calls[0]["context"]["job"]["job_phase"], "checkpoint", "the fresh session runs the assessment checkpoint")
        self.assertEqual(new_calls[0]["context"]["round_handoff"], {"source_run_id": first["current_run"]["id"], **HANDOFF})
        self.assertIn("check it against the repository's current state", new_calls[0]["prompt"])
        self.assertEqual(new_calls[0]["context"]["goal"], first["objective"]["original_goal"])
        self.assertIn("tasks", new_calls[0]["context"]["team"], "the task board is still in the first prompt")
        self.assertTrue(new_calls[0]["cwd"].is_dir())
        self.assertIsNone(new_calls[1]["session_id"], "the next stage's first call starts fresh again")
        self.assertEqual(new_calls[1]["context"]["round_handoff"],
                         {"source_run_id": new_calls[0]["context"]["job"]["run_id"], **HANDOFF})
        self.assertEqual(new_calls[2]["session_id"], self.session(final), "the next job resumes the new session")
        self.assertTrue(all("round_handoff" not in call["context"] for call in new_calls[2:]))

    async def test_directed_followup_and_a_new_run_also_rotate(self):
        # Catches rotation being wired to only the all-members natural followup path, missing the other user-round entries.
        room_id, state = await self.finished_room()
        old = self.session(state)
        await self.service.send_message(room_id, "Change the value again.", "claude", str(uuid4()), intent="continue",
                                        binding=state["continuation"]["binding"])
        await self.settle()
        directed = await self.service.read_room(room_id)
        self.assertEqual(len(self.claude_moves(directed)), 1)
        self.assertNotEqual(self.session(directed), old)
        self.assertEqual(self.events(directed, "run_started")[-1]["session_rotated"], True)
        new_session = self.session(directed)
        run = directed["current_run"]
        await self.service.start_run(room_id, "Add a follow-up note.", "all", str(uuid4()),
                                     run_id=run["id"], revision=run["revision"], digest=run["digest"])
        await self.settle()
        after_run = await self.service.read_room(room_id)
        self.assertEqual(len(self.claude_moves(after_run)), 2)
        self.assertNotEqual(self.session(after_run), new_session)

    async def test_missing_handoff_costs_no_correction_and_moves_on_with_a_host_record(self):
        # Catches a missing handoff being treated as an error (extra call), keeping the session the round ended
        # in, or leaving the new session with no record at all.
        self.round_handoffs = [None]
        room_id, state = await self.finished_room()
        self.assertEqual(self.events(state, "round_handoff_recorded"), [])
        self.assertEqual(self.events(state, "format_correction_queued"), [])
        old, calls = self.session(state), len(self.claude_calls())
        final = await self.follow_up(room_id, state)
        self.assertNotEqual(self.session(final), old)
        self.assertEqual([event.get("written_by") for event in self.claude_moves(final)], ["host"])
        first = self.claude_calls()[calls]
        self.assertIsNone(first["session_id"])
        self.assertEqual(first["context"]["round_handoff"]["unverified"], [round_handoff.HOST_HANDOFF_NOTE])

    async def test_malformed_handoff_is_noted_without_correction_and_replaced_by_a_host_record(self):
        # Catches a schema-escaping handoff forcing a format retry, being half-stored, or reaching the new session.
        self.round_handoffs = [{"goal": "Kept.", "done": [" "], "decisions": [], "unverified": [], "key_files": []}]
        room_id, state = await self.finished_room()
        self.assertEqual(len(self.events(state, "round_handoff_invalid")), 1)
        self.assertEqual(self.events(state, "round_handoff_recorded"), [])
        self.assertEqual(self.events(state, "format_correction_queued"), [])
        old, calls = self.session(state), len(self.claude_calls())
        self.assertNotEqual(self.session(await self.follow_up(room_id, state)), old)
        self.assertEqual(self.claude_calls()[calls]["context"]["round_handoff"]["unverified"], [round_handoff.HOST_HANDOFF_NOTE])

    async def test_a_checkpoint_continue_opens_the_next_stage_in_new_sessions(self):
        # Catches the next stage's new tasks resuming the sessions that finished the last stage's, or the
        # checkpoint's record not reaching the stage it was written for. A continue starts a new run.
        self.stage_decisions = {1: "continue"}
        room_id, state = await self.finished_room()
        self.assertEqual(state["objective"]["stage"], 2)
        runs = list(dict.fromkeys(call["context"]["job"]["run_id"] for call in self.claude_calls()))
        self.assertEqual(len(runs), 2)
        self.assertEqual(sorted((event["provider"], event["scope"]) for event in self.events(state, "partner_session_rotated")),
                         [("claude", "round"), ("codex", "round")])
        stage_two = [call for call in self.claude_calls() if call["context"]["job"]["run_id"] == runs[1]]
        self.assertIsNone(stage_two[0]["session_id"])
        self.assertEqual(stage_two[0]["context"]["round_handoff"], {"source_run_id": runs[0], **HANDOFF})
        self.assertEqual({call["session_id"] for call in stage_two[1:]}, {self.session(state)})
        self.assertTrue(all("round_handoff" not in call["context"] for call in stage_two[1:]))

    async def test_a_rejected_checkpoints_record_is_not_handed_on(self):
        # Catches the new session trusting a handoff from a checkpoint proposal the reviewer rejected, when
        # the revised proposal left none.
        self.reject_first_checkpoint = True
        self.round_handoffs = [HANDOFF, None]
        room_id, state = await self.finished_room()
        self.assertEqual(len(self.events(state, "round_handoff_recorded")), 1)
        old, calls = self.session(state), len(self.claude_calls())
        final = await self.follow_up(room_id, state)
        self.assertNotEqual(self.session(final), old)
        record = self.claude_calls()[calls]["context"]["round_handoff"]
        self.assertEqual((record["decisions"], record["unverified"]), ([], [round_handoff.HOST_HANDOFF_NOTE]))

    async def test_a_restart_keeps_the_handoff_and_its_pending_delivery(self):
        # Catches the handoff or the owed first-call delivery existing only in memory.
        room_id, state = await self.finished_room()
        old = self.session(state)
        await self.service.shutdown()
        self.service = RoomService(self.root / "rooms.sqlite3", self.root / "workspaces", native_invoke=self.fake, registry=default_registry())
        self.install_usage()
        self.assertEqual((await self.service.read_room_state(room_id))["latest_round_handoff"]["handoff"], HANDOFF)
        before = len(self.claude_calls())
        final = await self.follow_up(room_id, await self.service.read_room(room_id))
        self.assertNotEqual(self.session(final), old)
        self.assertEqual(self.claude_calls()[before]["context"]["round_handoff"]["goal"], HANDOFF["goal"])

    async def test_rotation_gate_refuses_every_unsafe_or_ineligible_state(self):
        # Catches a single gate being dropped. Each row breaks exactly one condition on an otherwise eligible
        # call: Claude's T1 work call taken up again after the round's checkpoint, a milestone of its session.
        room_id, state = await self.finished_room()
        store = self.service.store
        with store._connection() as db:
            job = dict(db.execute("SELECT j.id,j.room_id,j.provider FROM jobs j JOIN team_jobs t ON t.job_id=j.id "
                                  "WHERE j.room_id=? AND j.provider='claude' AND t.phase='work'", (room_id,)).fetchone())
            checkpoint = dict(db.execute("SELECT j.id,j.room_id,j.provider FROM jobs j JOIN team_jobs t ON t.job_id=j.id "
                                         "WHERE j.room_id=? AND j.provider='claude' AND t.phase='checkpoint'", (room_id,)).fetchone())

        def attempt(apply=None, call=job):
            with store._connection(write=True) as db:
                if apply is not None:
                    apply(db)
                result = store._team.rotate_at_milestone(db, call)
                session = db.execute("SELECT session_id FROM members WHERE room_id=? AND provider='claude'", (room_id,)).fetchone()[0]
                db.rollback()
            return result, session

        def alter(sql, *parameters):
            def apply(db):
                db.execute(sql, parameters)
            return apply

        cases = {
            "identity uncertain": alter("UPDATE members SET identity_uncertain=1 WHERE room_id=? AND provider='claude'", room_id),
            "no current session": alter("UPDATE members SET session_id=NULL WHERE room_id=? AND provider='claude'", room_id),
            "in-flight job": alter("UPDATE jobs SET status='working' WHERE id=(SELECT id FROM jobs WHERE room_id=? AND provider='claude' "
                                   "AND id<>? LIMIT 1)", room_id, job["id"]),
            "unknown job in the session": alter("UPDATE jobs SET status='unknown' WHERE id=?", checkpoint["id"]),
            "nothing finished in the session": alter("DELETE FROM events WHERE room_id=? AND json_extract(value_json,'$.kind')='session_milestone' "
                                                     "AND json_extract(value_json,'$.provider')='claude'", room_id),
            "its own task waits to go on": alter("UPDATE shared_tasks SET status='assigned' WHERE room_id=? AND id='T1'", room_id),
            "another call about the same task": alter("UPDATE team_jobs SET phase='review',task_id='T1' WHERE job_id=?", checkpoint["id"]),
            "not a native room": alter("UPDATE rooms SET mode='project_folder' WHERE id=?", room_id),
        }
        self.assertEqual(attempt(), (True, None), "precondition: the unaltered call moves to a new session")
        for name, apply in cases.items():
            with self.subTest(name=name):
                self.assertEqual(attempt(apply), (False, None if name == "no current session" else self.session(state)))
        self.assertEqual(attempt(call=checkpoint), (False, self.session(state)), "a call about no task is no boundary in a round")

    async def test_prompt_asks_claude_for_the_record_where_a_milestone_can_end(self):
        # Catches the writing instruction vanishing from a call that can end a task or a round, reaching
        # planning or checkpoint review, or reaching Codex, whose schema has no handoff field.
        await self.finished_room()
        asked = {(call["agent"], call["context"]["job"]["job_phase"]) for call in self.fake.calls if "fill handoff" in call["prompt"]}
        self.assertEqual(asked, {("claude", "work"), ("claude", "checkpoint")})
        for call in self.fake.calls:
            if "fill handoff" in call["prompt"]:
                self.assertIn("null is accepted", call["prompt"])


    async def test_only_long_running_phases_are_asked_to_report_progress(self):
        # Catches the instruction vanishing from work calls, which brought back 76 silent minutes on a real room,
        # or leaking into planning and checkpoint calls that have nothing to report.
        await self.finished_room()
        phases = {call["context"]["job"]["job_phase"]: call["prompt"] for call in self.fake.calls}
        self.assertIn("at least every 15 minutes of work", phases["work"])
        self.assertNotIn("every 15 minutes", phases["checkpoint"])
        self.assertNotIn("every 15 minutes", phases["plan"])


SMALL = {"input_tokens": 1000, "cache_read_input_tokens": 30000, "cache_creation_input_tokens": 4000, "output_tokens": 500}
BROKEN_HANDOFF = {"goal": "Missing every list."}


class TaskHandoffService(unittest.IsolatedAsyncioTestCase):
    """Two or three tasks in one round, driven through real storage and the service's own job loop."""
    create = native.NativeRoomServiceTests.create
    settle = native.NativeRoomServiceTests.settle
    asyncTearDown = native.NativeRoomServiceTests.asyncTearDown

    async def asyncSetUp(self):
        await native.NativeRoomServiceTests.asyncSetUp(self)
        native.planned_owners(self.service)
        self.fake.handler = self.handler
        self.task_ids = ["T1", "T2"]
        self.usage = lambda phase, task_id: SMALL   # what each Claude call reports having sent; no decision reads it
        self.handoff_on = {"T1"}                    # tasks whose work or review result carries a record
        self.handoff_value = HANDOFF
        self.reject_once = set()                    # tasks whose first review asks for changes
        self.independent = False                    # tasks may run in any order
        self.record_once = set()                    # tasks that leave a record only on their first result
        # Codex sessions move with a record the host writes (test_host_handoff_rotation).
        self.codex_reports_usage = False
        invoke = self.service.native_invoke
        async def with_usage(agent, prompt, cwd, session_id=None, **options):
            result = await invoke(agent, prompt, cwd, session_id=session_id, **options)
            context = json.loads(prompt.split("CONTEXT DATA:\n", 1)[1])
            if agent == "claude" or self.codex_reports_usage:
                result["usage"] = self.usage(context["job"]["job_phase"], (context.get("task") or {}).get("id"))
            return result
        self.service.native_invoke = with_usage

    def handler(self, agent, context, cwd):
        phase, board, task = context["job"]["job_phase"], context["team"], context["task"]
        if phase in {"plan", "coordinate"}:
            commands = []
            if not board["tasks"] and agent == board["plan_author"]:
                for index, task_id in enumerate(self.task_ids):
                    commands += [native.proposal(task_id, paths=[f"{task_id}.py"], capability="python",
                                                 dependencies=[] if self.independent else self.task_ids[:index][-1:]), {"type": "claim", "task_id": task_id}]
            if board["tasks"] or commands:
                commands.append({"type": "plan_ready"})
            return native_reply(context, commands)
        if phase == "user":
            # The host telling a partner with nothing to do what waits behind busy partners; it has nothing to add.
            return native_reply(context, [])
        if phase == "work":
            (cwd / f"{task['id']}.py").write_text(f"VALUE = {len(self.work_calls()) + 1}\n")
            return self.with_record(agent, task, native_reply(context, [{"type": "complete", "task_id": task["id"], "result": "Updated the file."}]))
        if phase == "review":
            verdict = "changes_requested" if task["id"] in self.reject_once else "accept"
            self.reject_once.discard(task["id"])
            return self.with_record(agent, task, native_reply(context, [{"type": "review", "task_id": task["id"], "verdict": verdict, "reason": "Read the exact tree."}]))
        if phase == "checkpoint":
            return native_reply(context, [{"type": "checkpoint", "decision": "complete", "summary": "All done.", "next_goal": None,
                                           "scope_reference": context["objective"]["scope_reference"], "question": None}])
        if phase == "checkpoint_review":
            return native_reply(context, [{"type": "checkpoint_review", "verdict": "accept", "reason": "Goal and delivery compared.",
                                           "proposal_digest": context["objective"]["checkpoint_proposal"]["proposal_digest"]}])
        self.fail(phase)

    def with_record(self, agent, task, reply):
        if agent == "claude" and task["id"] in self.handoff_on:
            reply["commands"][0]["handoff"] = self.handoff_value
            if task["id"] in self.record_once:
                self.handoff_on.discard(task["id"])
        return reply

    def calls(self, phase=None, task_id=None, agent="claude"):
        return [call for call in self.fake.calls if call["agent"] == agent
                and (phase is None or call["context"]["job"]["job_phase"] == phase)
                and (task_id is None or (call["context"].get("task") or {}).get("id") == task_id)]

    def work_calls(self):
        return self.calls("work")

    async def run_room(self, participants=None):
        self.service.store.parallel_limits = lambda: {"claude": 3, "codex": 3}  # a fresh session reviews when one partner is alone
        created = await self.create(participants=participants)
        await self.settle()
        state = await self.service.read_room(created["room"]["id"])
        self.assertEqual(state["objective"]["status"], "complete", state["team"])
        return state

    def events(self, state, kind):
        return [event for event in state["events"] if event["kind"] == kind]

    async def test_next_task_starts_a_new_session_that_carries_only_the_record(self):
        # Catches the record being lost, the old session being resumed, or the record being replayed on later calls.
        self.task_ids = ["T1", "T2", "T3"]
        state = await self.run_room()
        rotated = self.events(state, "partner_session_rotated")
        self.assertEqual([(event["provider"], event["scope"]) for event in rotated],
                         [("claude", "task"), ("codex", "task"), ("claude", "task"), ("codex", "task")])
        self.assertEqual(self.events(state, "task_handoff_recorded")[0]["task_id"], "T1")
        first, second, third = (self.calls("work", task)[0] for task in ("T1", "T2", "T3"))
        self.assertIsNotNone(first["session_id"])
        self.assertIsNone(second["session_id"], "the second task must not resume the session that did the first")
        self.assertEqual({key: second["context"]["round_handoff"][key] for key in HANDOFF}, HANDOFF)
        self.assertIn("the record the earlier session left when it finished its last task or round", second["prompt"])
        self.assertIsNone(third["session_id"], "every task that follows a finished one starts a new session")
        self.assertEqual(third["context"]["round_handoff"]["unverified"], [round_handoff.HOST_HANDOFF_NOTE],
                         "T2 left no record, so T1's is not handed on again")
        checkpoint = self.calls("checkpoint")[0]
        self.assertIsNotNone(checkpoint["session_id"], "the new session is resumed afterwards")
        self.assertNotIn("round_handoff", checkpoint["context"])

    async def test_every_claude_task_call_is_asked_and_codex_never(self):
        # Catches the record being asked only of a session judged large, or Codex being given an instruction
        # its schema cannot answer.
        self.handoff_on = set()
        self.codex_reports_usage = True
        await self.run_room()
        self.assertTrue(all("fill handoff" in call["prompt"] for call in self.calls("work")))
        self.assertFalse(any("fill handoff" in call["prompt"] for call in self.fake.calls if call["agent"] != "claude"))
        self.assertFalse(any("handoff_requested" in call["context"] for call in self.fake.calls))
        # Codex is never asked for a record; when it moves, the host writes one for it.
        moved = [call for call in self.calls("review", agent="codex") if call["session_id"] is None]
        self.assertEqual([call["context"]["task"]["id"] for call in moved], ["T2"])
        self.assertEqual(moved[0]["context"]["round_handoff"]["unverified"], [round_handoff.HOST_HANDOFF_NOTE])

    async def test_no_record_costs_no_correction_call_and_still_moves_on(self):
        # Catches a skipped record costing an extra model call, or keeping the session it should leave.
        self.handoff_on = set()
        state = await self.run_room()
        self.assertEqual([(event["provider"], event.get("written_by")) for event in self.events(state, "partner_session_rotated")],
                         [("claude", "host"), ("codex", "host")])
        self.assertEqual([call["session_id"] is None for call in self.calls("work")], [False, True])
        self.assertEqual(len(self.calls("work")), 2)
        self.assertEqual(self.events(state, "format_correction_queued"), [])

    async def test_malformed_record_is_noted_and_replaced_by_a_host_record(self):
        # Catches a broken record reaching the new session, or stopping the task.
        self.handoff_value = BROKEN_HANDOFF
        state = await self.run_room()
        self.assertEqual(len(self.events(state, "round_handoff_invalid")), 1)
        second = self.calls("work", "T2")[0]
        self.assertIsNone(second["session_id"])
        self.assertEqual(second["context"]["round_handoff"]["unverified"], [round_handoff.HOST_HANDOFF_NOTE])

    async def test_rework_of_the_same_task_keeps_its_memory(self):
        # Catches a rejected attempt being corrected by a session that no longer remembers it.
        self.reject_once = {"T1"}
        state = await self.run_room()
        attempts = self.calls("work", "T1")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[1]["session_id"], attempts[0]["session_id"])
        self.assertNotIn("round_handoff", attempts[1]["context"])
        self.assertIsNone(self.calls("work", "T2")[0]["session_id"], "the next task still moves on")
        self.assertEqual(len([event for event in self.events(state, "partner_session_rotated") if event["provider"] == "claude"]), 1)

    async def test_rework_of_an_earlier_task_keeps_the_session_even_after_another_tasks_record(self):
        # Catches a rejected task being reworked by a new session that only knows a different task's record.
        self.independent = True
        self.handoff_on = {"T2"}
        self.reject_once = {"T1"}
        await self.run_room()
        rework = self.calls("work", "T1")[1]
        self.assertIsNotNone(rework["session_id"])
        self.assertNotIn("round_handoff", rework["context"])

    async def test_a_later_result_without_a_record_makes_the_old_record_stale(self):
        # Catches a new session being handed a record written before the rework it never heard about.
        self.handoff_on = {"T1"}
        self.record_once = {"T1"}
        self.reject_once = {"T1"}
        await self.run_room()
        second = self.calls("work", "T2")[0]
        self.assertIsNone(second["session_id"])
        self.assertEqual(second["context"]["round_handoff"]["unverified"], [round_handoff.HOST_HANDOFF_NOTE])

    async def test_a_lone_partners_review_is_a_fresh_session_then_the_next_task_moves(self):
        # Catches the author's own session reviewing its work, and the accepted review's record going unused.
        self.handoff_on = {"T1"}
        state = await self.run_room(participants=["claude"])
        work, review = self.calls("work", "T1")[0], self.calls("review", "T1")[0]
        self.assertIsNotNone(work["session_id"])
        self.assertIsNone(review["session_id"])
        self.assertIsNone(self.calls("work", "T2")[0]["session_id"])
        self.assertEqual(self.events(state, "task_handoff_recorded")[-1]["task_id"], "T1")

    async def test_rejected_review_records_nothing(self):
        # Catches a record written while the task is still open being trusted as finished work.
        self.handoff_on = {"T1"}
        self.reject_once = {"T1"}
        state = await self.run_room(participants=["claude"])
        kinds = [event["job_id"] for event in self.events(state, "task_handoff_recorded")]
        reviews = [call for call in self.calls("review", "T1")]
        self.assertEqual(len(reviews), 2)
        self.assertEqual(len(kinds), len(self.calls("work", "T1")) + 1, "both attempts and the accepting review, not the rejecting one")

    async def test_checkpoint_and_last_task_never_rotate(self):
        # Catches a round-end judgement starting without the session that did the work.
        self.task_ids = ["T1"]
        state = await self.run_room()
        self.assertEqual(self.events(state, "partner_session_rotated"), [])
        self.assertEqual(self.calls("checkpoint")[0]["session_id"], self.calls("work", "T1")[0]["session_id"])


if __name__ == "__main__":
    unittest.main()
