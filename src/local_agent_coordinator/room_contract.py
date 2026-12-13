"""Error type, text checks and command shapes shared by the room stores.

Kept free of every store so room_store, team_store, objective_store and the
response schema can all depend on it without importing one another.
"""
from __future__ import annotations


# Beanest sets no count or size bound on what partners write or on how many
# partners a room holds: the agents themselves have none, so neither does the
# room. Shape, identity and safety are still checked.


class RoomError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


COMMAND_FIELDS = {
    "propose": {"type", "id", "title", "description", "acceptance", "dependencies", "write_paths", "capability"},
    "claim": {"type", "task_id"},
    # request_review: the partner that did the work asks another partner (or, with nobody
    # else, another session of its own) to look at the result before it counts as done.
    # false or null settles it at once; a command without the field asks, as every
    # result used to.
    "complete": {"type", "task_id", "result", "request_review"},
    # question and options: what a block that waits for the user asks, apart from the
    # background in reason (block_contract.decision_ask). Optional: an older reply has neither.
    "block": {"type", "task_id", "reason", "cause", "question", "options"},
    "review": {"type", "task_id", "verdict", "reason"},
    "request_help": {"type", "task_id", "to", "text", "capability", "repair_paths"},
    "plan_ready": {"type"},
    "checkpoint": {"type", "decision", "summary", "next_goal", "scope_reference", "question", "options"},
    "checkpoint_review": {"type", "verdict", "reason", "proposal_digest"},
    # The plan author's mid-run edit of a task nobody has started: its full new
    # dependency list and a narrowed write_paths. It reuses existing field names,
    # so the stable union schema keeps its fields and only gains this kind.
    "adjust": {"type", "task_id", "dependencies", "write_paths"},
    # A work call adding files to its own task's write_paths when no unfinished
    # task holds them, applied before its result is imported. Existing field
    # names again, so the stable union schema only gains this kind.
    "extend": {"type", "task_id", "write_paths"},
    # Any partner's split of this round's work among the members: shares maps a
    # member id to 0-100. The one field this adds to the union schema is shares.
    "allocate": {"type", "shares", "reason"},
}
# Fields a command may leave out: they came after release, or ask nothing of a reply that has
# nothing to say there. A command without them means what it meant before they existed.
OPTIONAL_COMMAND_FIELDS = {"block": frozenset({"cause", "question", "options"}), "checkpoint": frozenset({"options"}),
                           "complete": frozenset({"request_review"}), "request_help": frozenset({"repair_paths"})}
# Fields that only say what a command asks the user. Null, they are left out of the command,
# so a reply that asks nothing reads exactly as one written before they existed.
ASK_FIELDS = {"block": ("question", "options"), "checkpoint": ("options",)}


def without_empty_ask(command):
    for key in ASK_FIELDS.get(command.get("type"), ()):
        if key in command and command[key] is None:
            del command[key]
    return command


def checked_message(value: object) -> str:
    from .message_capacity import checked_message_text, MessageCapacityError
    try:
        return checked_message_text(value)
    except MessageCapacityError as error:
        raise RoomError(error.code) from None


def checked_text(value: object, maximum: int | None = None) -> str:
    """Non-empty text without NUL. maximum is only for identifiers (request and
    task ids); what a partner writes is never bounded by length."""
    if (not isinstance(value, str) or not value.strip() or maximum is not None and len(value) > maximum
            or "\0" in value):
        raise RoomError("invalid_text")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise RoomError("invalid_text") from None
    return value.strip()
