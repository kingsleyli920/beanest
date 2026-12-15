"""Explicit blocker classifications; labels describe a cause, never authority."""

BLOCK_CAUSES = frozenset({"technical", "user_decision", "permission_required", "external_dependency", "coordination_required"})
LEGACY_BLOCK_CAUSE = "unclassified"
# Only these two ask the user: a choice that is theirs, or a permission only
# they can grant. Every other block a partner raises, a missing cause included,
# goes back to the partners, who replan, hand the work to someone else or try
# another way. The host never turns those into a question for the user.
USER_BLOCK_CAUSES = frozenset({"user_decision", "permission_required"})
PARTNER_BLOCK_CAUSES = (BLOCK_CAUSES | {LEGACY_BLOCK_CAUSE}) - USER_BLOCK_CAUSES


# What a partner asks the user beside its block's reason (or a wrap-up's summary): one plain
# question and 2-4 options, each a short label and what choosing it leads to. Both are optional
# and read leniently: what does not hold is dropped, never the reply, because the partner's own
# tool would put any question to the user as it is.
MIN_DECISION_OPTIONS, MAX_DECISION_OPTIONS = 2, 4


def _plain(value):
    return value.strip() if isinstance(value, str) and value.strip() and "\0" not in value else None


def decision_options(value):
    """The usable options, at most four; fewer than two is no choice, so none."""
    options = []
    for item in value if isinstance(value, list) else ():
        if isinstance(item, str):
            item = {"label": item}
        label = _plain(item.get("label")) if isinstance(item, dict) else None
        if label is None or any(option["label"] == label for option in options):
            continue
        options.append({"label": label, "effect": _plain(item.get("effect")) or "",
                        # One recommendation at most: a second one recommends nothing.
                        "recommended": item.get("recommended") is True and not any(option["recommended"] for option in options)})
        if len(options) == MAX_DECISION_OPTIONS:
            break
    return options if len(options) >= MIN_DECISION_OPTIONS else []


def decision_ask(question, options):
    """{"question", "options"} for the user's card, or None when the partner gave neither."""
    question, options = _plain(question), decision_options(options)
    return {"question": question, "options": options} if question or options else None


class BlockContractError(ValueError):
    code = "invalid_block_cause"

    def __init__(self):
        super().__init__(self.code)


def normalize_block_cause(value=None):
    """Keep legacy missing/null causes unknown; never infer them from prose.

    A technical label does not override a human instruction or permit an action.
    Owner, permissions and repeated-failure handling remain host decisions.
    """
    if value is None:
        return LEGACY_BLOCK_CAUSE
    if not isinstance(value, str) or value not in BLOCK_CAUSES:
        raise BlockContractError()
    return value
