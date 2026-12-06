"""Which language partners write to the room in.

Kept on its own so both the room prompts and the native command line can carry the
same rule without the adapters depending on the room modules.
"""
from __future__ import annotations

import re


# Beanest talks to partners in English; without saying whose language counts, a partner
# answering a host-written call (a recovery inspection) replied in English to a Chinese room, and
# progress notes, which read as narration rather than replies, still slipped into English.
USER_LANGUAGE = ("Write every message to the room, short progress notes included, in the language the user writes "
                 "their goal and messages in, even though Beanest's own instructions to you are in English.")

LANGUAGES = ("Chinese", "Japanese", "Korean")
_KANA = re.compile(r"[぀-ヿ]")
_HANGUL = re.compile(r"[가-힯]")
_HAN = re.compile(r"[一-鿿]")
# Paths, identifiers, URLs and code spans say nothing about the language the user writes in.
# Split into tokens and drop those, rather than matching them with a pattern that backtracks
# over a long run of text with no break in it.
_CODE_SPAN = re.compile(r"`[^`]*`")
_TOKEN_BREAK = re.compile(r"[\s　-〿＀-￯]+")
_CODE_MARK = re.compile(r"[/\\_=]")
# The opening of a goal says what language it is in; a long goal is not read whole.
_SAMPLE = 4096


def language_of(text):
    """Name the user's language when its script makes it plain, or None.

    A goal mostly written in CJK prose is named; an English goal that mentions a
    Chinese name, or one made of paths and identifiers, is left to the general rule.
    """
    if not isinstance(text, str):
        return None
    tokens = _TOKEN_BREAK.split(_CODE_SPAN.sub(" ", text[:_SAMPLE]))
    prose = " ".join(token for token in tokens if not _CODE_MARK.search(token))
    kana, hangul, han = (len(pattern.findall(prose)) for pattern in (_KANA, _HANGUL, _HAN))
    words = len(re.findall(r"[A-Za-z]+", prose))
    if kana + hangul + han == 0 or kana + hangul + han < words:
        return None
    return "Japanese" if kana else "Korean" if hangul else "Chinese"


def language_rule(language=None):
    """The rule for a call; a named language survives a session that no longer holds the goal."""
    if language is None:
        return USER_LANGUAGE
    if language not in LANGUAGES:
        raise ValueError("unknown user language")
    return (f"The user writes in {language}. Write every message to the room, short progress notes included, "
            f"in {language}, even though Beanest's own instructions to you, and the code and tools you work with, "
            f"are in English. The notes you write between tool calls are shown to the user as they are: write "
            f"\"{_EXAMPLES[language]}\", not \"Now the clone() function: record the hashes.\"")


# Named in #151, the language still slipped in runs of code edits: a fresh session wrote
# "Now the clone() function: patch the validator and record hashes." between Chinese notes.
_EXAMPLES = {
    "Chinese": "现在改 clone() 函数，记下哈希。",
    "Japanese": "次に clone() 関数を直して、ハッシュを記録します。",
    "Korean": "이제 clone() 함수를 고치고 해시를 기록합니다.",
}
