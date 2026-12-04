"""Optional choices a partner offers the user while it keeps working.

A partner ends a message with a fenced block, one short option per line:

    Should the next check use the shorter window?
    ```choices
    Use the shorter window
    Keep the original window
    ```

The block is read only when it is the last thing in the message and well
formed. The message text is never changed: a malformed block is simply an
ordinary message, so nothing the partner wrote is lost. The answer is an
ordinary user message whose text is the chosen option; the partner never waits
for it.
"""
from __future__ import annotations

import re

MIN_CHOICES = 2
MAX_CHOICES = 4
MAX_LABEL_CHARACTERS = 80
OPENING_FENCE = "```choices"
CLOSING_FENCE = "```"
# A partner may keep its list habit inside the block; the marker is not part of the option.
_LIST_MARKER = re.compile(r"^(?:[-*•]|\d{1,2}[.)])\s+")


def message_choices(text):
    """The validated options at the end of a partner message, or None."""
    if not isinstance(text, str):
        return None
    lines = text.rstrip().split("\n")
    if len(lines) < 2 + MIN_CHOICES + 1 or lines[-1].strip() != CLOSING_FENCE:
        return None
    openings = [index for index, line in enumerate(lines[:-1]) if line.strip() == OPENING_FENCE]
    if not openings:
        return None
    start = openings[-1]
    # The question itself: options alone give the user nothing to decide about.
    if not "\n".join(lines[:start]).strip():
        return None
    labels = []
    for line in lines[start + 1:-1]:
        label = _LIST_MARKER.sub("", line.strip(), count=1).strip()
        if label:
            labels.append(label)
    if (not MIN_CHOICES <= len(labels) <= MAX_CHOICES or len(set(labels)) != len(labels)
            or any(len(label) > MAX_LABEL_CHARACTERS or CLOSING_FENCE in label
                   or any(ord(character) < 32 for character in label) for label in labels)):
        return None
    return [{"id": f"c{index}", "label": label} for index, label in enumerate(labels, 1)]


def choice_fields(text):
    """Event fields for a partner message: empty unless it carries valid choices."""
    choices = message_choices(text)
    return {"choices": choices, "non_blocking": True} if choices else {}
