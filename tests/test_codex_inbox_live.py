"""The installed Codex CLI really runs the inbox hook Beanest gives it, and the model really gets the words.

Opt-in (BEANEST_LIVE_CODEX=1) because it starts the real `codex` binary. No model is
called: Codex gets a new empty CODEX_HOME, the key "dummy" and a provider whose
base_url is a local stand-in for the Responses API. The stand-in answers with the
event shapes of Codex's own test fixtures (codex-rs/core/tests/common/responses.rs,
rust-v0.144.4): one shell_command call, then a closing message, and records what
Codex sends. Run it again after a Codex upgrade: it fails if the hook's key, its
trust hash or its output format stop matching what that version reads.

Test-only changes to Beanest's own path: the subscription check is answered
confirmed, forced_login_method="chatgpt" is dropped and model_provider names the
stand-in. The hook flags, the progress file and the invocation are Beanest's own.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

from local_agent_coordinator import adapters, job_progress, native_adapters as native

USAGE = {"input_tokens": 0, "input_tokens_details": None, "output_tokens": 0, "output_tokens_details": None, "total_tokens": 0}


def responses(command):
    return [
        [{"type": "response.created", "response": {"id": "resp-1"}},
         {"type": "response.output_item.done", "item": {"type": "function_call", "call_id": "call-1",
          "name": "shell_command", "arguments": json.dumps({"command": command})}},
         {"type": "response.completed", "response": {"id": "resp-1", "usage": USAGE}}],
        [{"type": "response.created", "response": {"id": "resp-2"}},
         {"type": "response.output_item.done", "item": {"type": "message", "role": "assistant", "id": "msg-1",
          "content": [{"type": "output_text", "text": "done"}]}},
         {"type": "response.completed", "response": {"id": "resp-2", "usage": USAGE}}],
    ]


class StandIn:
    def __init__(self, script):
        self.requests, owner = [], self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if not self.path.endswith("/responses"):
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                owner.requests.append(json.loads(body))
                events = script[min(len(owner.requests), len(script)) - 1]
                data = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = lambda self: (self.send_response(404), self.send_header("Content-Length", "0"), self.end_headers())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@unittest.skipUnless(os.environ.get("BEANEST_LIVE_CODEX") == "1" and shutil.which("codex"),
                     "set BEANEST_LIVE_CODEX=1 to run the installed Codex CLI against a local stand-in model")
class CodexInboxLive(unittest.IsolatedAsyncioTestCase):
    async def call(self, permission, command, session=None, root=None):
        root = root or Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "home").mkdir(exist_ok=True)
        (root / "cwd").mkdir(exist_ok=True)
        stand_in = StandIn(responses(command))
        self.addCleanup(stand_in.close)
        port = stand_in.server.server_address[1]
        real_command, real_environment = native.native_command, adapters._environment

        def command_line(*args, **kwargs):
            argv = real_command(*args, **kwargs)
            index = argv.index('forced_login_method="chatgpt"')
            del argv[index - 1:index + 1]
            argv[argv.index('model_provider="openai"')] = 'model_provider="standin"'
            provider = (f'model_providers.standin={{name="standin",base_url="http://127.0.0.1:{port}/v1",'
                        'wire_api="responses",env_key="STANDIN_KEY"}')
            return argv[:2] + ["-c", provider] + argv[2:]

        def environment(*, inherit=False):
            return {**real_environment(inherit=inherit), "STANDIN_KEY": "dummy", "CODEX_SQLITE_HOME": str(root / "home")}

        async def confirmed(*_args, **_kwargs):
            return {"subscription_confirmed": True, "cleanup_confirmed": True, "authMethod": "chatgpt"}

        progress = job_progress.create_progress_file(root / "progress")
        words = f"Please also update the README ({permission}, after {command})."
        job_progress.append_inbox(progress, "Message from the user, sent while this call was running", words)
        with adapters.account_home("codex", str(root / "home")), patch.object(native, "native_command", command_line), \
                patch.object(adapters, "_environment", environment), patch.object(adapters, "_subscription_status", confirmed):
            result = await native.invoke_native("codex", "go", root / "cwd", session, timeout=120,
                                                permission=permission, progress_file=str(progress))
        self.assertEqual((result["status"], result["cleanup_confirmed"]), ("completed", True), result.get("failure_code"))
        self.assertEqual(len(stand_in.requests), 2)
        handed = [part["text"] for item in stand_in.requests[1]["input"] if item.get("role") == "developer"
                  for part in item.get("content", []) if words in part.get("text", "")]
        self.assertEqual(len(handed), 1, "the user's words reach the model beside the tool result, once")
        self.assertTrue(handed[0].startswith("Arrived for you while this call runs"))
        return root, result

    async def test_every_mode_hands_over_the_inbox_after_a_tool_call(self):
        # Catches a key, hash or flag Codex does not read: it then never runs the hook.
        for permission in ("plan", "read_only", "workspace_write", "full_access"):
            with self.subTest(permission=permission):
                await self.call(permission, "printf tool-output-one")

    async def test_a_resumed_thread_gets_the_hook_too(self):
        root, first = await self.call("full_access", "printf one")
        await self.call("full_access", "printf two", session=first["session_id"], root=root)

    async def test_after_a_command_with_long_output_the_words_still_arrive(self):
        # Catches the hook marking the inbox read while Codex drops its answer (its input was not read).
        # Binary output: each NUL byte becomes \u0000 in the hook's JSON input, 240 KB in a real run,
        # far past what a pipe holds unread. The message was lost exactly this way.
        await self.call("full_access", "head -c 400000 /dev/zero")


if __name__ == "__main__":
    unittest.main()
