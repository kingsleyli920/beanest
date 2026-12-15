"""The Claude Code hook that hands a running call what has reached its inbox.

Run as the real script in a real subprocess, the way the tool starts it.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from local_agent_coordinator import inbox_hook, job_progress

SCRIPT = Path(inbox_hook.__file__)


class InboxHook(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.progress = job_progress.create_progress_file(Path(self.temp.name) / "p")

    def run_hook(self, environment=None):
        env = {"PATH": os.environ.get("PATH", "")}
        env.update({"BEANEST_PROGRESS_FILE": str(self.progress)} if environment is None else environment)
        done = subprocess.run([sys.executable, "-I", str(SCRIPT)], input='{"tool_name":"Bash"}', capture_output=True,
                              text=True, env=env, timeout=20)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        return done.stdout

    def context(self, output):
        value = json.loads(output)
        self.assertEqual(sorted(value), ["hookSpecificOutput"])
        self.assertEqual(value["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        return value["hookSpecificOutput"]["additionalContext"]

    def test_each_entry_is_handed_over_once_in_the_form_the_tool_reads(self):
        # Catches the hook saying nothing, repeating old entries after every tool call, or printing
        # plain text (which this tool does not pass on to the model).
        self.assertEqual(self.run_hook(), "", "no inbox yet: nothing to say")
        job_progress.append_inbox(self.progress, "Message from the user, sent while this call was running", "Stop moving the mouse.")
        job_progress.append_inbox(self.progress, "Request from codex (task B3) about a.py, which your task V8 holds", "Leave me three minutes.")
        first = self.context(self.run_hook())
        self.assertTrue(first.startswith(inbox_hook.HEADING))
        self.assertEqual(first[len(inbox_hook.HEADING):],
                         "## Message from the user, sent while this call was running\nStop moving the mouse.\n\n"
                         "## Request from codex (task B3) about a.py, which your task V8 holds\nLeave me three minutes.")
        self.assertEqual(self.run_hook(), "", "nothing new since the last tool call")
        job_progress.append_inbox(self.progress, "Message from the user, sent while this call was running", "十二图就是十二途。")
        self.assertEqual(self.context(self.run_hook())[len(inbox_hook.HEADING):],
                         "## Message from the user, sent while this call was running\n十二图就是十二途。")
        self.assertEqual(self.run_hook(), "")

    def test_a_10000_character_message_is_handed_over_whole_once(self):
        # Catches the old 4000/8000-character cut that dropped the rest of a user's message while marking it read.
        text = "".join(f"第{index:04d}句照原文。" for index in range(1000))
        self.assertEqual(len(text), 10000)
        job_progress.append_inbox(self.progress, "Message from the user, sent while this call was running", text)
        job_progress.append_inbox(self.progress, "From the user", "z" * 3900)
        handed = self.context(self.run_hook())
        self.assertEqual(handed[len(inbox_hook.HEADING):],
                         "## Message from the user, sent while this call was running\n" + text
                         + "\n\n## From the user\n" + "z" * 3900)
        self.assertEqual(len(handed), len(inbox_hook.HEADING) + 13978)
        self.assertEqual(self.run_hook(), "", "counted as read only once it was all handed over")

    def test_it_stays_silent_and_harmless_when_anything_is_off(self):
        # Catches a tool call failed or delayed by the hook: no variable, a missing file, a planted link,
        # a broken offset file. Each must end quietly with nothing printed.
        self.assertEqual(self.run_hook({}), "")
        self.assertEqual(self.run_hook({"BEANEST_PROGRESS_FILE": str(Path(self.temp.name) / "gone.progress")}), "")
        target = Path(self.temp.name) / "elsewhere"
        target.write_text("## private\nnot the inbox\n")
        os.symlink(target, job_progress.inbox_path(self.progress))
        self.assertEqual(self.run_hook(), "", "a link in the inbox's place is not followed")
        os.unlink(job_progress.inbox_path(self.progress))
        job_progress.append_inbox(self.progress, "From the user", "hello")
        Path(str(job_progress.inbox_path(self.progress)) + ".seen").write_text("not a number")
        self.assertTrue(self.context(self.run_hook()).endswith("## From the user\nhello"))

    def test_a_long_tool_result_is_taken_whole_before_the_inbox_is_marked_read(self):
        # Catches the hook exiting without reading its input. Codex writes the whole input first and
        # throws the hook's answer away when that write fails (run_command in
        # codex-rs/hooks/src/engine/command_runner.rs, rust-v0.144.4). After a command with long output
        # the hook had already marked the user's message read, so the message was lost.
        job_progress.append_inbox(self.progress, "From the user", "Please also update the README.")
        # The fields Codex 0.144.4 sent this hook after a shell command in a real run; that call's
        # input was 240,701 bytes, far past what a pipe holds unread.
        payload = json.dumps({
            "session_id": "01a26e10-872a-70c3-aed3-e84f9b310366", "turn_id": "01a26e10-8747-7140-8f05-7a7e99f6943e",
            "transcript_path": "/tmp/home/sessions/2026/12/12/rollout-2026-12-12T23-21-46-01a26e10-872a-70c3-aed3-e84f9b310366.jsonl",
            "cwd": "/tmp/project", "hook_event_name": "PostToolUse", "model": "gpt-5.6-sol",
            "permission_mode": "bypassPermissions", "tool_name": "Bash", "tool_input": {"command": "npm test"},
            "tool_response": "Exit code: 0\nOutput:\n" + "ok 1 - a passing check\n" * 10000, "tool_use_id": "call-1"}).encode()
        self.assertGreater(len(payload), 240000)
        process = subprocess.Popen([sys.executable, "-I", str(SCRIPT)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env={"PATH": os.environ.get("PATH", ""),
                                                                "BEANEST_PROGRESS_FILE": str(self.progress)})
        written = 0
        try:
            while written < len(payload):  # all of it, as Codex's write_all does
                written += os.write(process.stdin.fileno(), payload[written:])
        except BrokenPipeError:
            pass
        finally:
            process.stdin.close()
            process.stdin = None  # communicate() on Python 3.12 flushes stdin and fails on a closed one
        stdout, stderr = process.communicate(timeout=20)
        self.assertEqual((written, process.returncode, stderr), (len(payload), 0, b""),
                         "Codex discards the answer of a hook that did not take its whole input")
        self.assertTrue(self.context(stdout.decode()).endswith("## From the user\nPlease also update the README."))

    def test_the_offset_file_goes_with_the_call(self):
        # Catches the hook's own bookkeeping being left behind in the runtime folder after the call.
        job_progress.append_inbox(self.progress, "From the user", "hello")
        self.run_hook()
        seen = Path(str(job_progress.inbox_path(self.progress)) + ".seen")
        self.assertEqual((seen.exists(), seen.stat().st_mode & 0o777), (True, 0o600))
        job_progress.remove_progress_file(self.progress)
        self.assertEqual([seen.exists(), job_progress.inbox_path(self.progress).exists(), Path(self.progress).exists()], [False, False, False])
