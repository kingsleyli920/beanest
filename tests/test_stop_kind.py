"""The room page and the room list read one stop_kind, judged like the host's own resumes."""
import unittest

from local_agent_coordinator.room_service import RoomService


def snapshot(*, status="stopped", phase="stopped", reason="service_shutdown", mode="autonomous", failover=True,
             lifecycle="active", origin=None, tasks=()):
    return {"room": {"id": "room", "lifecycle_state": lifecycle},
            "objective": {"status": status, "execution_policy": {"mode": mode, "quota_failover": failover},
                          "next_step": {"origin": origin} if origin else None},
            "team": {"phase": phase, "stop_reason": reason, "tasks": list(tasks)}}


class Store:
    def __init__(self, repeated=False, recovery_reason=None):
        self.repeated = repeated
        self.recovery_reason = recovery_reason
        self.scene_recoveries = 0
        self.task_attempts = 0

    def native_recovery_reason(self, room_id):
        return self.recovery_reason

    def auto_continue_state(self, room_id):
        return "fingerprint", self.repeated

    def kept_scene(self, room_id):
        return {"code": "native_side_effects_unconfirmed", "scopes": ["task:T1"], "attempts": self.scene_recoveries}

    def task_budget(self, room_id):
        return {"code": "cli_nonzero_exit", "scopes": ["task:T1"], "attempts": self.task_attempts, "continues": 0,
                "limit": 6, "spent": self.task_attempts >= 6}


def service(repeated=False):
    value = RoomService.__new__(RoomService)
    value.store = Store(repeated)
    value._stop_kinds = {}
    return value


RESTART = {"action": "restart-objective", "can_send": True}


class StopKindTest(unittest.TestCase):
    def test_a_stop_the_host_continues_reads_auto_only_while_the_continue_can_be_sent(self):
        self.assertEqual(service()._stop_kind(snapshot(), RESTART), "auto")
        self.assertIsNone(service()._stop_kind(snapshot(), {**RESTART, "can_send": False}))
        self.assertIsNone(service()._stop_kind(snapshot(), {**RESTART, "action": "message"}))
        self.assertIsNone(service()._stop_kind(snapshot(), None))

    def test_a_stop_that_came_back_after_an_automatic_continue_is_still_the_hosts(self):
        # Catches the host giving a repeated stop up to the user after one try.
        self.assertEqual(service(repeated=True)._stop_kind(snapshot(), RESTART), "auto")

    def test_user_and_keep_scene_stops_wait_for_the_user(self):
        for reason in ("cancel_requested", "objective_calls_exhausted", "native_cleanup_unconfirmed", "execution_unknown"):
            self.assertIsNone(service()._stop_kind(snapshot(reason=reason), RESTART), reason)

    def test_all_partners_out_of_quota_is_a_wait_only_with_quota_failover(self):
        self.assertEqual(service()._stop_kind(snapshot(reason="all_partners_quota_exhausted"), None), "quota_wait")
        self.assertIsNone(service()._stop_kind(snapshot(reason="all_partners_quota_exhausted", failover=False), None))

    def test_only_an_active_autonomous_objective_resumes_by_itself(self):
        self.assertIsNone(service()._stop_kind(snapshot(mode="step"), RESTART))
        self.assertIsNone(service()._stop_kind(snapshot(lifecycle="archived"), RESTART))

    def test_a_task_block_resumes_by_itself_only_when_every_block_is_recoverable(self):
        host = {"status": "blocked", "block_cause": None, "blocked_reason": "team_task_permission"}
        replan = {"status": "blocked", "block_cause": "coordination_required", "blocked_reason": "需要补一个任务"}
        question = {"status": "blocked", "block_cause": "user_decision", "blocked_reason": "用哪个方案？"}
        block = dict(status="needs_user", phase="working", reason=None, origin="task_block")
        self.assertEqual(service()._stop_kind(snapshot(**block, tasks=[host, replan]), None), "auto")
        self.assertIsNone(service()._stop_kind(snapshot(**block, tasks=[host, question]), None))
        self.assertEqual(service(repeated=True)._stop_kind(snapshot(**block, tasks=[host]), None), "auto")

    def test_a_block_the_partners_resolve_resumes_by_itself_and_a_question_for_the_user_does_not(self):
        # Catches: a technical, external or uncategorised block shown as waiting for the user,
        # and a user decision or permission block shown as continuing by itself.
        block = dict(status="needs_user", phase="working", reason=None, origin="task_block")
        for cause in ("technical", "external_dependency", "unclassified", "coordination_required"):
            task = {"status": "blocked", "block_cause": cause, "blocked_reason": "The service is not reachable."}
            self.assertEqual(service()._stop_kind(snapshot(**block, tasks=[task]), None), "auto", cause)
        for cause in ("user_decision", "permission_required"):
            task = {"status": "blocked", "block_cause": cause, "blocked_reason": "May I delete the old export?"}
            self.assertIsNone(service()._stop_kind(snapshot(**block, tasks=[task]), None), cause)

    def test_a_task_the_host_tried_six_times_waits_for_the_user(self):
        # Catches a stop or a block that keeps reading "continues by itself" after the host's last
        # try on its task (stop_policy.TASK_AUTO_ATTEMPTS).
        block = dict(status="needs_user", phase="working", reason=None, origin="task_block")
        host = {"status": "blocked", "block_cause": None, "blocked_reason": "cli_nonzero_exit"}
        for attempts, expected in ((0, "auto"), (5, "auto"), (6, None), (9, None)):
            value = service(); value.store.task_attempts = attempts
            self.assertEqual(value._stop_kind(snapshot(reason="cli_nonzero_exit"), RESTART), expected, attempts)
            value = service(); value.store.task_attempts = attempts
            self.assertEqual(value._stop_kind(snapshot(**block, tasks=[host]), None), expected, attempts)

    def test_a_kept_scene_without_an_unknown_call_in_the_new_run_still_uses_audited_recovery(self):
        value = RoomService.__new__(RoomService)
        value.store = type("Store", (), {
            "native_continuation_requires_recovery": lambda self, room_id: False,
            "dispatchable_member_ids": lambda self, room_id: ["kimi"],
            "kept_scene": lambda self, room_id: {"code": "native_recovery_unpublished_changes", "attempts": 0},
            "task_budget": lambda self, room_id: None,
        })()
        value._generic_restart_available = lambda current: True
        current = snapshot(reason="native_recovery_unpublished_changes")
        current["room"].update(mode="native_project", status="needs_user")
        current.update(jobs=[], executions=[], members=[], project={"available": True})
        current["current_run"] = {"id": "run", "revision": 3, "digest": "digest", "can_recover_native": False,
                                  "native_recovery_reason": "native_recovery_unavailable", "can_restart_objective": True}
        continuation = value._natural_continuation(current)
        self.assertEqual((continuation["action"], continuation["can_send"]), ("recover-native", True))
        self.assertEqual(value._stop_kind(current, continuation), "auto")

    def test_a_timed_out_call_and_repeated_results_are_continued_by_the_host(self):
        # Catches: one call running out of time, or the partners repeating themselves, being
        # presented as a stop the user must resolve.
        for reason in ("deadline_exceeded", "budget_exhausted", "objective_no_progress"):
            self.assertEqual(service()._stop_kind(snapshot(reason=reason), RESTART), "auto", reason)

    def test_the_list_shows_an_automatic_continue_only_after_the_room_read_judged_the_same_stop(self):
        # The list poll never runs the full read, so it cannot see whether the continue can be sent.
        value, listed = service(), snapshot()
        listed["current_run"] = {"id": "run"}
        self.assertIsNone(value._listed_stop_kind(listed))
        value._stop_kinds["room"] = (value._stop_kind_key(listed), "auto")
        self.assertEqual(value._listed_stop_kind(listed), "auto")
        value._stop_kinds["room"] = (value._stop_kind_key(listed), None)
        self.assertIsNone(value._listed_stop_kind(listed), "the room read found the continue unsendable")
        moved = snapshot(reason="cli_nonzero_exit"); moved["current_run"] = {"id": "run"}
        value._stop_kinds["room"] = (value._stop_kind_key(listed), "auto")
        self.assertIsNone(value._listed_stop_kind(moved), "a judgement of another stop is not reused")
        self.assertEqual(value._listed_stop_kind(snapshot(reason="all_partners_quota_exhausted")), "quota_wait")


class QuotaBlockedRecoveryTests(unittest.TestCase):
    # Catches: two 九烛 rooms stopped when Claude hit its 5-hour limit mid-tool (a kept scene).
    # No partner had quota for the recovery, so every automatic continue was refused, yet both
    # rooms read "马上自动继续" for the hour and a half until the reset.
    RECOVER = {"action": "recover-native", "can_send": True}

    def kept(self, recovery_reason):
        value = snapshot(phase="unknown", reason="native_side_effects_unconfirmed")
        value["current_run"] = {"id": "run", "native_recovery_reason": recovery_reason}
        return value

    def test_the_room_reads_a_quota_wait_while_no_partner_can_take_the_recovery(self):
        self.assertEqual(service()._stop_kind(self.kept("agent_quota_exhausted"), self.RECOVER), "quota_wait")
        self.assertEqual(service()._stop_kind(self.kept(None), self.RECOVER), "auto")
        ordinary = snapshot(reason="service_shutdown"); ordinary["current_run"] = {"id": "run", "native_recovery_reason": "agent_quota_exhausted"}
        self.assertEqual(service()._stop_kind(ordinary, RESTART), "auto", "only a kept scene waits on the recovery")

    def test_a_kept_scene_the_host_recovered_three_times_waits_for_the_user(self):
        # Catches a kept scene that keeps reading "continues by itself" after the host's last try.
        for attempts, expected in ((0, "auto"), (2, "auto"), (3, None), (7, None)):
            value = service(); value.store.scene_recoveries = attempts
            self.assertEqual(value._stop_kind(self.kept(None), self.RECOVER), expected, attempts)

    def test_the_list_reads_the_same_quota_wait_for_a_scheduled_continue(self):
        for recovery_reason, expected in (("agent_quota_exhausted", "quota_wait"), (None, "auto")):
            value = service(); value.store.recovery_reason = recovery_reason
            listed = self.kept(None)
            value._auto_continues = {"room": {"key": ("run", "native_side_effects_unconfirmed"), "task": None}}
            self.assertEqual(value._listed_stop_kind(listed), expected, recovery_reason)


if __name__ == "__main__":
    unittest.main()


class ListedStopKindTests(unittest.TestCase):
    def listed(self, *, scheduled, repeated=False, stop_reason="cli_nonzero_exit"):
        value = service(repeated)
        value._auto_continues = {"room": scheduled} if scheduled else {}
        value._quota_handoff_waiting = lambda snapshot: False
        value._stop_kind_candidate = lambda snapshot: "auto"
        value._stop_kind_key = lambda snapshot: "key"
        listed = {"room": {"id": "room"}, "current_run": {"id": "run"}, "team": {"stop_reason": stop_reason}}
        return value._listed_stop_kind(listed)

    def test_the_list_shows_a_continue_the_host_has_already_scheduled(self):
        # Catches: the sidebar calling an auto-continuing room "stopped" until it is opened.
        self.assertEqual(self.listed(scheduled={"key": ("run", "cli_nonzero_exit"), "task": None}), "auto")

    def test_the_list_does_not_promise_a_continue_the_host_will_not_make(self):
        # Catches: a stale schedule for another stop being shown as this one's.
        self.assertIsNone(self.listed(scheduled=None))
        self.assertIsNone(self.listed(scheduled={"key": ("run", "other_stop"), "task": None}))

    def test_the_list_keeps_showing_the_continue_for_a_stop_that_came_back(self):
        # Catches: the sidebar calling a room "stopped" while the host is still retrying it.
        self.assertEqual(self.listed(scheduled={"key": ("run", "cli_nonzero_exit"), "task": None}, repeated=True), "auto")
