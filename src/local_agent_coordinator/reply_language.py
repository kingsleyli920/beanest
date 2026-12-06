"""Which language partners write to the room in.

Kept on its own so both the room prompts and the native command line can carry the
same rule without the adapters depending on the room modules.
"""
from __future__ import annotations


# Beanest talks to partners in English; without saying whose language counts, a partner
# answering a host-written call (a recovery inspection) replied in English to a Chinese room, and
# progress notes, which read as narration rather than replies, still slipped into English.
USER_LANGUAGE = ("Write every message to the room, short progress notes included, in the language the user writes "
                 "their goal and messages in, even though Beanest's own instructions to you are in English.")
