"""Run by Claude Code around a compaction: keep the language rule across the summary.

The compaction summary is written in English. Right after it, a partner in a Chinese
room went on in English for 24 minutes and 16 notes ("Two references, both original
with no third-party input. Generating the two images now."), although the system prompt
named Chinese all along. So the rule goes to both sides of the summary: before it, as
instructions for writing the summary (PreCompact); after it, as the words the next note
follows (SessionStart, source "compact").

Standalone on purpose, like inbox_hook: it is started by file path with nothing but the
standard library, and gets the hook event and the rule as its two arguments.
"""
import json
import sys

HEADINGS = {
    "PreCompact": ("Write this summary in the language the rule below names, keeping code, paths, commands and "
                   "quoted output as they are, and carry the rule into the summary word for word: "),
    "SessionStart": "The conversation was just compacted. Keep to this rule for every note from here on: ",
}


def main(argv):
    if len(argv) != 3 or argv[1] not in HEADINGS or not argv[2].strip():
        return
    text = HEADINGS[argv[1]] + argv[2]
    if argv[1] == "PreCompact":
        sys.stdout.write(text)  # PreCompact's stdout is taken as instructions for the summary
    else:
        sys.stdout.write(json.dumps({"hookSpecificOutput": {
            "hookEventName": "SessionStart", "additionalContext": text}}))


if __name__ == "__main__":
    try:
        main(sys.argv)
    except Exception:  # a hook never stops the session it serves
        pass
