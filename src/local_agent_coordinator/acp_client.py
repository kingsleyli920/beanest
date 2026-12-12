"""What every ACP partner shares: one owned stdio peer and one call over it.

Kimi Code and DeepSeek Harness both speak the Agent Client Protocol (JSON-RPC
over stdio). This module holds the parts that do not depend on which tool is
on the other end: the connection and its reverse requests, the handshake, the
accumulation of a turn's session updates, cancel, cleanup of the owned process
group (and the ``cleanup_confirmed`` it proves) and the skeleton of a call.

What differs per tool is passed in, never inherited: ``run_turn`` takes a
plain hooks object whose methods start the tool, configure its session, mark
its own log before the prompt, prove the finished turn from that log and add
what that log says about a failure. See ``run_turn`` for the exact contract.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import math
import os
from pathlib import Path
import time
from uuid import uuid4

from . import adapters


# The text shown when a reverse permission request carries no readable title.
DEFAULT_QUESTION = "Kimi Code 请求确认一项原生操作。"
PROTOCOL_VERSION = 1
CLIENT_INFO = {"name": "beanest", "version": "0.4.0"}


class ACPError(RuntimeError):
    def __init__(self, code, *, rpc_code=None):
        self.code, self.rpc_code = code, rpc_code
        self.rpc_method = None
        super().__init__(code)


class ACPConnection:
    """One owned stdio peer; reverse requests never execute host file tools."""
    def __init__(self, process, *, on_update=None, permission="plan", sandboxed=False):
        self.process, self.on_update, self.permission = process, on_update, permission
        self.sandboxed = sandboxed
        self.pending, self.sequence = {}, 0
        self.reader = asyncio.create_task(self._read())
        self.stderr = asyncio.create_task(self._drain_stderr())

    async def _drain_stderr(self):
        while await self.process.stderr.read(65536):
            pass

    def _read_only_answer(self, params):
        """The option id that settles this one tool request.

        Inside the read-only call's write-denying sandbox the tool may run: the
        operating system, not the partner, keeps the project unchanged.
        Otherwise the tool is refused and the partner carries on without it.
        Beanest cannot put the question in front of the user while the call
        runs, and an answer given later reaches only a new call, which asks
        again; stopping would only wait. Under Full Access it is approved once.
        """
        if not isinstance(params, dict) or not isinstance(params.get("options"), list):
            return None
        options = [item for item in params["options"] if isinstance(item, dict) and isinstance(item.get("optionId"), str)]
        # Full Access is the user's approval of everything the tool can do, as
        # Codex never asks and Claude bypasses permissions: a question the
        # partner still raises is answered as the user would, so Beanest is never stricter.
        if self.permission == "full_access":
            return next((item["optionId"] for item in options if item.get("kind") == "allow_once"), None)
        kinds = ("allow_once",) if self.sandboxed else ()
        return next((item["optionId"] for kind in (*kinds, "reject_once", "reject_always")
                     for item in options if item.get("kind") == kind), None)

    async def send(self, value):
        self.process.stdin.write(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8") + b"\n")
        await self.process.stdin.drain()

    async def request(self, method, params):
        self.sequence += 1
        identifier = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[identifier] = future
        try:
            await self.send({"jsonrpc": "2.0", "id": identifier, "method": method, "params": params})
            return await future
        except ACPError as error:
            error.rpc_method = method
            # -32000 also carries ordinary provider/session failures. Only an
            # actual authenticate failure establishes this handshake label.
            if method == "authenticate" and error.rpc_code == -32000:
                error.code = "native_auth_unconfirmed"
                error.args = (error.code,)
            raise
        finally:
            self.pending.pop(identifier, None)

    async def _read(self):
        failure = "native_protocol_invalid"
        try:
            # A line of any length is read whole; readline() would fail past
            # the stream's buffer limit and end the call.
            async for raw in adapters.read_lines(self.process.stdout):
                row = adapters._strict_json(raw)
                if not isinstance(row, dict) or row.get("jsonrpc") != "2.0":
                    raise ACPError(failure)
                if "method" in row:
                    method, params = row["method"], row.get("params", {})
                    if method == "session/update" and "id" not in row:
                        if self.on_update is not None:
                            await self.on_update(params)
                    elif "id" in row:
                        # Approved once under Full Access, otherwise refused once; only a
                        # question without that option still stops the call.
                        answer = self._read_only_answer(params) if method == "session/request_permission" else None
                        if answer is not None:
                            await self.send({"jsonrpc": "2.0", "id": row["id"], "result": {"outcome": {"outcome": "selected", "optionId": answer}}})
                        elif method == "session/request_permission" and isinstance(params, dict):
                            if self.on_update is not None:
                                tool = params.get("toolCall", {})
                                title = tool.get("title") if isinstance(tool, dict) else None
                                options = [item.get("name") for item in params.get("options", [])
                                           if isinstance(item, dict) and isinstance(item.get("name"), str)]
                                await self.on_update({"permission_required": True,
                                    "question": title if isinstance(title, str) else DEFAULT_QUESTION,
                                    "options": options})
                            await self.send({"jsonrpc": "2.0", "id": row["id"], "result": {"outcome": {"outcome": "cancelled"}}})
                        else:
                            await self.send({"jsonrpc": "2.0", "id": row["id"], "error": {"code": -32601, "message": "Method not supported"}})
                elif type(row.get("id")) is int and row["id"] in self.pending:
                    future = self.pending[row["id"]]
                    if future.done():
                        raise ACPError(failure)
                    if "error" in row:
                        error = row["error"]
                        if not isinstance(error, dict) or type(error.get("code")) is not int:
                            raise ACPError(failure)
                        future.set_exception(ACPError("native_provider_error", rpc_code=error["code"]))
                    elif isinstance(row.get("result"), dict):
                        future.set_result(row["result"])
                    else:
                        raise ACPError(failure)
                else:
                    raise ACPError(failure)
        except ACPError as error:
            failure = error.code
        except (OSError, ValueError, UnicodeError, RecursionError, AttributeError):
            pass
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(ACPError(failure))

    async def close(self):
        if self.process.stdin is not None:
            self.process.stdin.close()
        for task in (self.reader, self.stderr):
            if not task.done():
                task.cancel()
        await asyncio.gather(self.reader, self.stderr, return_exceptions=True)


async def initialize(connection, *, authenticate=None):
    """ACP v1 handshake; ``authenticate`` names the login method when the tool needs one."""
    result = await connection.request("initialize", {"protocolVersion": PROTOCOL_VERSION, "clientCapabilities": {},
                                      "clientInfo": dict(CLIENT_INFO)})
    if result.get("protocolVersion") != PROTOCOL_VERSION:
        raise ACPError("native_protocol_invalid")
    if authenticate is not None:
        await connection.request("authenticate", {"methodId": authenticate})
    return result


class TurnUpdates:
    def __init__(self, callback):
        from .native_adapters import _Stream
        self.callback = callback
        self.active = False
        self.session_id = None
        self.tools, self.events = {}, []
        self.text = ""
        self.permission_required = False
        self.question = None
        self.possible_effects = False
        self.unreadable_tools = set()
        self.progress = _Stream("kimi", True, None)

    @property
    def tool_results(self):
        return sum(item["state"] in {"completed", "failed"} for item in self.tools.values())

    async def __call__(self, params):
        if params.get("permission_required"):
            self.permission_required = True
            question = params.get("question", DEFAULT_QUESTION)
            options = params.get("options", [])
            text = question + ("\n" + " / ".join(options) if options else "")
            self.question = text
            return
        if not self.active:
            return  # session/load's replay is not a new tool invocation.
        if not isinstance(params, dict) or params.get("sessionId") != self.session_id:
            raise ACPError("native_session_identity_mismatch")
        # An update this host cannot read is skipped, never a reason to end the
        # turn: partners add update kinds, tool kinds and states between
        # releases. What may have been a tool still counts as a possible effect.
        update = params.get("update")
        if not isinstance(update, dict):
            self.possible_effects = True
            return
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content", {})
            if isinstance(content, dict) and content.get("type") == "text" and isinstance(content.get("text"), str):
                # The final answer is kept whole, whatever its length.
                self.text += content["text"]
        elif kind in {"tool_call", "tool_call_update"}:
            identifier = update.get("toolCallId")
            if not isinstance(identifier, str) or not 1 <= len(identifier) <= 256:
                self.possible_effects = True
                return
            native_state = update.get("status", self.tools.get(identifier, {}).get("state", "pending"))
            if not isinstance(native_state, str) or native_state not in {"pending", "in_progress", "completed", "failed"}:
                # A state a newer release added. Whether this tool finished is
                # no longer known, so it stays out of the counts and never
                # leaves the turn looking unpaired.
                if identifier not in self.tools and identifier not in self.unreadable_tools:
                    self.text = ""  # Still a tool: what was said before it is not the final answer.
                self.tools.pop(identifier, None)
                self.unreadable_tools.add(identifier)
                self.possible_effects = True
                return
            if identifier in self.unreadable_tools:
                return
            if identifier not in self.tools:
                self.tools[identifier] = {"kind": "other", "state": "pending"}
                self.text = ""
            tool = self.tools[identifier]
            native_kind = update.get("kind", tool["kind"])
            tool["kind"] = native_kind if isinstance(native_kind, str) else "other"
            tool["state"] = native_state
            tool_kind = {"read": "file_read", "edit": "file_write", "delete": "file_write",
                         "execute": "shell", "search": "file_search", "fetch": "network"}.get(tool["kind"], "tool")
            self.possible_effects |= tool["kind"] not in {"read", "search"}
            state = {"pending": "started", "in_progress": "running"}.get(native_state, native_state)
            # ACP streams content updates while a tool keeps the same state.
            # Persist activity transitions per tool, not each output chunk;
            # inputs, failure evidence and pairing above still see every update.
            activity = (tool_kind, state)
            if tool.get("activity") == activity:
                return
            tool["activity"] = activity
            event = {"type": "native_tool", "kind": tool_kind, "state": state,
                     "description": "工具已返回" if state in {"completed", "failed"} else "正在使用工具"}
            self.events.append(event)
            if self.callback is not None:
                returned = self.callback(dict(event))
                if inspect.isawaitable(returned):
                    await returned


def safe_failure_diagnostic(value):
    """One whitelist for the transport receipt and persisted host projection."""
    if not isinstance(value, dict):
        return None
    result = {}
    if value.get("phase") in {"handshake", "session", "configuration", "prompt", "compaction"}:
        result["phase"] = value["phase"]
    if value.get("reason") in {"provider_error", "provider_auth_error", "provider_context_limit", "provider_quota_exhausted",
                               "provider_rate_limited"}:
        result["reason"] = value["reason"]
    if value.get("rpc_method") in {"initialize", "authenticate", "session/new", "session/resume", "session/load",
                                   "session/set_model", "session/set_config_option", "session/set_mode", "session/prompt", "session/close"}:
        result["rpc_method"] = value["rpc_method"]
    if type(value.get("rpc_code")) is int and -(2**31) <= value["rpc_code"] < 2**31:
        result["rpc_code"] = value["rpc_code"]
    if type(value.get("http_status")) is int and 400 <= value["http_status"] <= 599:
        result["http_status"] = value["http_status"]
    if type(value.get("prompt_sent")) is bool:
        result["prompt_sent"] = value["prompt_sent"]
    return result or None


def _phase(method):
    """Which step of the call a failed request belongs to."""
    if method in {"initialize", "authenticate"}:
        return "handshake"
    if method in {"session/new", "session/load", "session/resume"}:
        return "session"
    if method in {"session/set_model", "session/set_config_option", "session/set_mode"}:
        return "configuration"
    return "prompt"


# --- checks before anything starts ---------------------------------------------

def check_call(prompt, cwd, session_id, timeout, permission, *, permissions, session_pattern):
    """Refuse a malformed call before any process exists; return the resolved working folder."""
    if (not isinstance(prompt, str) or not prompt
            or not isinstance(permission, str) or permission not in permissions):
        raise ValueError("invalid_prompt")
    if timeout is not None and (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0):
        raise ValueError("invalid_timeout")
    if session_id is not None and (not isinstance(session_id, str) or session_pattern.fullmatch(session_id) is None):
        raise ValueError("invalid_session_id")
    cwd = Path(cwd).resolve(strict=True)
    if not cwd.is_dir():
        raise ValueError("invalid_workspace")
    return cwd


def runtime_settings_of(runtime_settings):
    settings = runtime_settings or {}
    if not isinstance(settings, dict) or set(settings) - {"model", "effort"}:
        raise ValueError("invalid_runtime_settings")
    return settings


def with_response_schema(prompt, response_schema):
    """The prompt, asking for one JSON object of the schema when there is one."""
    if response_schema is None:
        return prompt
    if not isinstance(response_schema, dict) or response_schema.get("type") != "object":
        raise ValueError("invalid_response_schema")
    schema = json.dumps(response_schema, ensure_ascii=False, allow_nan=False)
    if len(schema.encode("utf-8")) > 64 * 1024:
        raise ValueError("invalid_response_schema")
    return prompt + "\nReturn your final answer as one JSON object matching this schema, without Markdown fences:\n" + schema


# --- the owned process -----------------------------------------------------------

async def release(process, connection, owned, tracker=None):
    """End the owned process group, then the connection; True only when no owned process is left."""
    from .native_adapters import _cleanup
    clean = await _cleanup(process, owned) if process is not None else True
    if connection is not None:
        await connection.close()
    if tracker is not None:
        tracker.cancel()
        await asyncio.gather(tracker, return_exceptions=True)
    return clean


def write_receipt(receipt_dir, record):
    """One private, never-overwritten receipt file; its path."""
    receipt_dir = Path(receipt_dir)
    receipt_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if receipt_dir.is_symlink() or receipt_dir.parent.is_symlink():
        raise ACPError("native_receipt_unavailable")
    receipt_path = str(receipt_dir / (str(uuid4()) + ".jsonl"))
    descriptor = os.open(receipt_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(json.dumps(record, allow_nan=False) + "\n")
    return receipt_path


# --- one call ----------------------------------------------------------------------

async def run_turn(hooks, prompt, cwd, session_id, timeout, *, permission, updates, receipt_dir=None, on_process=None):
    """One prompt in one owned session, from launch to the cleanup that proves nothing is left.

    ``hooks`` is a plain object for this one call. It provides:

    - ``agent``, ``auth_method``: what the execution observation reports.
    - ``session_pattern``: a compiled pattern every session id must match.
    - ``load_fallback``: resume an old session with ``session/load`` when the
      peer lacks ``session/resume``; without it that peer is refused.
    - ``async launch()`` -> (process, connection), wired to ``updates``.
    - ``async initialize(connection)`` -> the handshake result.
    - ``async configure(connection, session_id, session, resumed)``: model,
      effort, mode, before the prompt.
    - ``async before_prompt(session_id)``: mark the tool's own log.
    - ``async prove(session_id)`` -> proof: after a clean exit, the log's
      evidence that this turn completed; raise ACPError when it does not.
    - ``async settle(result, diagnostic, session_id, prompt_sent)`` ->
      diagnostic: after cleanup, what the log adds (usage, typed failure).
    - ``receipt(session_id, proof, clean, diagnostic)`` -> the receipt record.
    - ``on_cancelled(error)``: annotate a cancelled call before it is re-raised.
    - ``finish(result)``: add the agent's own fields to a finished result.
    """
    from .native_adapters import _ProcessWatch, _processes, _remember, _settle_cleanup
    process, connection, owned = None, None, {}
    result = {"session_id": session_id, "text": "", "status": "failed", "usage": None, "events": []}
    started = time.monotonic()
    proof, receipt_path, cancelled = None, None, None
    prompt_sent, diagnostic = False, None

    async def turn():
        nonlocal process, connection, session_id, proof, prompt_sent
        process, connection = await hooks.launch()
        if on_process is not None:
            on_process(process.pid)
        _remember(process.pid, owned, await asyncio.to_thread(_processes))
        initialized = await hooks.initialize(connection)
        resumed = session_id is not None
        if session_id is None:
            session = await connection.request("session/new", {"cwd": str(cwd), "mcpServers": []})
            session_id = session.get("sessionId")
        else:
            capabilities = initialized.get("agentCapabilities", {}).get("sessionCapabilities", {})
            if "resume" not in capabilities and not hooks.load_fallback:
                raise ACPError("native_protocol_invalid")
            method = "session/resume" if "resume" in capabilities else "session/load"
            session = await connection.request(method, {"sessionId": session_id, "cwd": str(cwd), "mcpServers": []})
        if not isinstance(session_id, str) or hooks.session_pattern.fullmatch(session_id) is None:
            raise ACPError("native_session_identity_mismatch")
        if session.get("sessionId", session_id) != session_id:
            raise ACPError("native_session_identity_mismatch")
        await hooks.configure(connection, session_id, session, resumed)
        await hooks.before_prompt(session_id)
        updates.session_id, updates.active = session_id, True
        prompt_sent = True  # A failed/cancelled send can still have reached the owned peer.
        response = await connection.request("session/prompt", {"sessionId": session_id,
                                                                "prompt": [{"type": "text", "text": prompt}]})
        updates.active = False
        if updates.permission_required:
            raise ACPError("native_permission_required")
        if response.get("stopReason") != "end_turn":
            raise ACPError("native_turn_incomplete")
        if any(item["state"] not in {"completed", "failed"} for item in updates.tools.values()):
            raise ACPError("native_tool_unpaired")
        # Native completion is independent of the coordinator's business
        # response format. Preserve raw text and finish the owned session;
        # the service parses the response and can request a format correction.
        await connection.request("session/close", {"sessionId": session_id})
        connection.process.stdin.close()
        await asyncio.wait_for(process.wait(), 10)
        if process.returncode != 0:
            raise ACPError("cli_nonzero_exit")
        # Closing the session and awaiting normal exit is the tool's flush
        # boundary; only then can its own log prove the turn.
        proof = await hooks.prove(session_id)

    tracker = None
    try:
        async def track():
            watch = _ProcessWatch()
            while True:
                if process is not None:
                    _remember(process.pid, owned, await asyncio.to_thread(watch.table))
                await asyncio.sleep(.2)
        tracker = asyncio.create_task(track())
        if timeout is not None:
            await asyncio.wait_for(turn(), timeout)
        else:
            await turn()
        result["status"] = "completed"
    except asyncio.CancelledError as error:
        cancelled = error
        if connection is not None and session_id is not None:
            try:
                await connection.send({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session_id}})
            except (OSError, RuntimeError):
                pass
    except (OSError, ValueError, RuntimeError, asyncio.TimeoutError) as error:
        result["failure_code"] = error.code if isinstance(error, ACPError) else "native_turn_unconfirmed"
        method = error.rpc_method if isinstance(error, ACPError) else None
        diagnostic = safe_failure_diagnostic({"phase": _phase(method), "rpc_method": method,
            "rpc_code": error.rpc_code if isinstance(error, ACPError) else None, "prompt_sent": prompt_sent})
    finally:
        clean, interrupted = await _settle_cleanup(release(process, connection, owned, tracker))
        if interrupted and cancelled is None:
            cancelled = asyncio.CancelledError()
        diagnostic = await hooks.settle(result, diagnostic, session_id, prompt_sent)
        if receipt_dir is not None:
            receipt_path = write_receipt(receipt_dir, hooks.receipt(session_id, proof, clean, diagnostic))
        observation = {"agent": hooks.agent, "permission": permission, "auth_method": hooks.auth_method,
            "tool_calls": len(updates.tools), "tool_results": updates.tool_results,
            "side_effects_possible": updates.possible_effects, "cleanup_confirmed": clean,
            "exit_code": process.returncode if process else None, "receipt_path": receipt_path,
            "duration_seconds": round(time.monotonic() - started, 3)}
        if diagnostic is not None:
            observation["failure_diagnostic"] = diagnostic
        if cancelled is not None:
            cancelled.native_execution = observation
            hooks.on_cancelled(cancelled)
            raise cancelled
    result.update(session_id=session_id, text=updates.text, events=updates.events,
                  cleanup_confirmed=clean, native_execution=observation)
    hooks.finish(result)
    if updates.permission_required and updates.question is not None:
        result["native_question"] = updates.question
    if not clean:
        result.update(status="failed", failure_code="native_cleanup_unconfirmed")
    return result
