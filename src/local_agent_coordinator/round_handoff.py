"""The short record a native session leaves at each milestone for the session after it.

A partner's session ends at its milestones, not at a size: when it finishes a
task (its complete command, or a review command that accepts) or a round (a
checkpoint), it leaves this record, and when it is next called about a
different task or in a new round it starts a new session that gets the record
and the path of the earlier session's own log (TeamStore.rotate_at_milestone).
Nothing is lost by moving: what the record does not say stays readable in that
log. The model writes the record, so it stays data: its shape is checked here
and it never grants permission or scope.
"""
from __future__ import annotations

# A partner whose reply has no handoff field (only Claude's stable schema carries
# one), or that left it null or malformed, gets a record the host writes from the task board.
HOST_HANDOFF_NOTE = ("The host wrote this record from the task board when this partner moved to a new session; "
                     "what the earlier session read, ran or decided without putting it in a task result is not in "
                     "it, but is in that session's own log where context.earlier_session_log names one.")
# Added to a partner's own record when its session went on working after writing it.
AFTER_RECORD_NOTE = ("The earlier session wrote this record before these later calls, which it does not cover: {calls}. "
                     "What they did is in that session's own log where context.earlier_session_log names one.")
_CALL_NAMES = {"plan": "planning", "coordinate": "planning", "user": "a reply to the user", "work": "work on {task}",
               "review": "a review of {task}", "help": "help with {task}", "checkpoint": "a checkpoint",
               "checkpoint_review": "a checkpoint review"}

# The partner decides how long its own record is: no length or count bound
# drops it. The prompt asks for a short record; that is guidance, not a gate.
_LISTS = ("done", "decisions", "unverified", "key_files")
_FIELDS = frozenset({"goal", *_LISTS})


def handoff_schema() -> dict:
    """Transport shape. Constant, because Claude's cached schema must not vary."""
    properties = {"goal": {"type": "string", "minLength": 1}}
    for name in _LISTS:
        properties[name] = {"type": "array", "items": {"type": "string", "minLength": 1}}
    return {"type": ["object", "null"], "properties": properties, "required": list(properties),
            "additionalProperties": False,
            "description": ("Used by a complete command, a review command with verdict accept and a checkpoint "
                            "command; null on every other command. The record the next task's or round's new "
                            "session starts from: facts and locations, not the story of how you worked.")}


def _text(value):
    return value.strip() if isinstance(value, str) and value.strip() and "\0" not in value else None


def normalized_handoff(value) -> dict | None:
    """The stored form, or None when any part breaks the shape."""
    if not isinstance(value, dict) or set(value) != _FIELDS:
        return None
    goal = _text(value["goal"])
    if goal is None:
        return None
    result = {"goal": goal}
    for name in _LISTS:
        entries = value[name]
        if not isinstance(entries, list):
            return None
        cleaned = [_text(entry) for entry in entries]
        if any(entry is None for entry in cleaned):
            return None
        result[name] = cleaned
    return result


def context_tokens(usage) -> int | None:
    """Tokens this call sent as context; None when the provider did not say.

    Kept beside a partner's record so a room shows how large sessions were when
    they moved on; no decision reads it. A Claude result adds up every API
    request of the turn, so a call with several tool rounds reads several
    times its real context. The last request's own count is the context size;
    the total is only the fallback.
    """
    if not isinstance(usage, dict):
        return None
    values = usage.get("last_iteration") or usage.get("values")
    if not isinstance(values, dict):
        return None
    parts = [values.get(key) for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")]
    return sum(parts) if all(type(part) is int for part in parts) else None


def call_names(calls):
    """(phase, task id) pairs as the words AFTER_RECORD_NOTE lists them in."""
    return ", ".join(_CALL_NAMES.get(phase, phase).format(task=task_id or "a task") for phase, task_id in calls)
