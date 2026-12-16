"""DeepSeek Harness (`dsh`) over its own ACP server: a pay-per-use partner.

What dsh 0.2.1 does on the wire (captured from the real binary, no key and a
local fake upstream; see tests/fixtures/fake_dsh.py):

- ``dsh --profile acp`` speaks ACP v1 on stdio. ``authenticate`` is a no-op,
  there are no session modes and no ``session/load``; ``session/resume`` and
  ``session/close`` exist. Config options are ``model`` (each value is the JSON
  text ``["deepseek-official","<model>"]``) and ``reasoning_effort``.
- Permission is not an ACP mode. dsh reads ``DSH_PERMISSION_MODE`` at launch:
  ``read-only`` and ``workspace-write`` run commands in dsh's own sandbox and
  ask ``session/request_permission`` before widening it; ``danger-full-access``
  never asks. That third one is dsh's highest mode.
- A failed turn answers ``session/prompt`` with JSON-RPC -32603 and only the
  provider's text. The typed code (AUTH, QUOTA, RATE_LIMIT, MISSING_CREDENTIAL)
  and HTTP status are in the session log's ``turn/end``.
- Spend is only in the session log: every model call's ``assistant/message``
  carries its model and token usage. ACP ``usage_update`` is context
  occupancy, not spend. Subagents log to child sessions naming their parent.
- The log is zstd unless the persistence plugin says ``compression: none``.
  Beanest owns each partner's DSH_HOME and passes that setting from the first
  run, so plain JSON lines can be read without a zstd decoder.

The key is read only for the child's environment, in DEEPSEEK_API_KEY, the
variable dsh reads; dsh does not pass it on to the commands it runs.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile

from . import acp_client, adapters, api_models, job_progress
from .acp_client import ACPConnection, ACPError, TurnUpdates, initialize, safe_failure_diagnostic


PROVIDER = "deepseek-official"
_SESSION = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_LOG_NAME = re.compile(r"session\.v([1-9][0-9]{0,3})\.jsonl\Z")
PATCH_NAME = "beanest-acp.patch.yml"
# The persistence plugin's whole config: its root as dsh ships it, and plain JSON lines.
PATCH = ("# Written by Beanest for this partner's own DSH_HOME. Session logs stay plain\n"
         "# JSON lines so Beanest can read each call's token usage and failure code.\n"
         "- id: session-persistence-jsonl\n"
         "  config:\n"
         "    root: !!js dshHomePath('sessions')\n"
         "    compression: none\n")
# Beanest's permission -> dsh's own permission preset. Full Access is dsh's highest.
PERMISSION_MODES = {"plan": "read-only", "read_only": "read-only",
                    "workspace_write": "workspace-write", "full_access": "danger-full-access"}
EFFORTS = api_models.HOSTS["dsh"]["efforts"]
_USAGE = {"inputTokens": "input_tokens", "outputTokens": "output_tokens",
          "cacheReadTokens": "cache_read_input_tokens", "cacheWriteTokens": "cache_creation_input_tokens"}
# dsh's typed failure codes -> what the room does with them.
KEY_CODES = frozenset({"AUTH", "MISSING_CREDENTIAL", "INVALID_CREDENTIAL"})
FAILURE_CODES = {"QUOTA": "subscription_limit_reached", "RATE_LIMIT": "provider_rate_limited",
                 **{code: "api_key_rejected" for code in KEY_CODES}}
DIAGNOSTIC_REASONS = {"QUOTA": "provider_quota_exhausted", "RATE_LIMIT": "provider_rate_limited",
                      **{code: "provider_auth_error" for code in KEY_CODES}}


class DshTurnUpdates(TurnUpdates):
    """dsh commits each assistant message whole, with its own messageId.

    A subagent's result starts another root turn, so one prompt can end with
    several messages; the reply is the last one, never their concatenation.
    """
    _message = None

    async def __call__(self, params):
        update = params.get("update") if isinstance(params, dict) else None
        if self.active and isinstance(update, dict) and update.get("sessionUpdate") == "agent_message_chunk":
            if update.get("messageId") != self._message:
                self._message, self.text = update.get("messageId"), ""
        await super().__call__(params)


def model_value(model):
    return json.dumps([PROVIDER, model], separators=(",", ":"))


def write_patch(home):
    """The partner's own patch file, rewritten only when its text differs."""
    home = Path(home)
    path = home / PATCH_NAME
    try:
        if path.is_file() and not path.is_symlink() and path.read_text(encoding="utf-8") == PATCH:
            return path
    except (OSError, UnicodeError):
        pass
    if path.is_symlink():
        raise ACPError("unsafe_partner_storage")
    descriptor, name = tempfile.mkstemp(prefix=".beanest-patch-", dir=home)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(PATCH)
        os.chmod(name, 0o600)
        os.replace(name, path)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass
    return path


# --- the session log ---------------------------------------------------------

def _header(path):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return None
        raw = stream.readline(65536)
    try:
        header = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        return None
    return header if isinstance(header, dict) and header.get("type") == "session" else None


def session_logs(home):
    """{session id: (log path, header)} for every plain session log under one DSH_HOME."""
    root = Path(home) / "sessions"
    result = {}
    if not root.is_dir() or root.is_symlink():
        return result
    for project in root.iterdir():
        if project.is_symlink() or not project.is_dir():
            continue
        for directory in project.iterdir():
            if directory.is_symlink() or not directory.is_dir() or not _SESSION.fullmatch(directory.name):
                continue
            logs = sorted(((int(match[1]), child) for child in directory.iterdir()
                           if (match := _LOG_NAME.fullmatch(child.name))), reverse=True)
            if not logs:
                continue
            header = _header(logs[0][1])
            if header is not None and header.get("id") == directory.name:
                result[directory.name] = (logs[0][1], header)
    return result


def session_tree(home, session_id, cwd):
    """This session's log and every subagent log under it, as {session id: path}."""
    logs = session_logs(home)
    root = logs.get(session_id)
    if root is None or root[1].get("cwd") != str(cwd):
        return {}
    tree = {session_id: root[0]}
    grew = True
    while grew:
        grew = False
        for identifier, (path, header) in logs.items():
            if identifier not in tree and header.get("parentSession") in tree:
                tree[identifier] = path
                grew = True
    return tree


def log_offsets(home, session_id, cwd):
    result = {}
    for identifier, path in session_tree(home, session_id, cwd).items():
        info = path.stat(follow_symlinks=False)
        result[identifier] = ((info.st_dev, info.st_ino), info.st_size)
    return result


def _appended(path, before, each):
    """Hand each row appended after a recorded offset to ``each``; return the size read through.

    A replaced or shrunk file is refused. How much a turn wrote is not evidence
    against it: a long turn is read to its end, one row at a time.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        identity, offset = before if before is not None else (None, 0)
        if (not stat.S_ISREG(info.st_mode) or identity is not None and identity != (info.st_dev, info.st_ino)
                or info.st_size < offset):
            raise ACPError("native_turn_unconfirmed")
        stream.seek(offset)
        while raw := stream.readline():
            if not raw.endswith(b"\n"):
                raise ACPError("native_turn_unconfirmed")
            row = json.loads(raw)
            if not isinstance(row, dict):
                raise ACPError("native_turn_unconfirmed")
            each(row)
        return info.st_size


def turn_facts(home, session_id, cwd, before):
    """What this call left in the logs: per-model usage, the root's turn ends, retries.

    Only numbers, model ids and dsh's typed codes are taken; no text leaves here.
    """
    usage, ends, retries, through = {}, [], 0, None
    for identifier, path in session_tree(home, session_id, cwd).items():
        root = identifier == session_id

        def take(row):
            nonlocal retries
            kind, data = row.get("type"), row.get("data")
            if not isinstance(data, dict):
                return
            if kind == "assistant/message" and isinstance(data.get("usage"), dict):
                source = data.get("message", {}).get("source", {}) if isinstance(data.get("message"), dict) else {}
                model = source.get("model") if isinstance(source, dict) else None
                counts = usage.setdefault(model if isinstance(model, str) and len(model) <= 200 else None,
                                          dict.fromkeys(_USAGE.values(), 0))
                for wire, field in _USAGE.items():
                    value = data["usage"].get(wire, 0)
                    if type(value) is not int or value < 0:
                        raise ACPError("native_turn_unconfirmed")
                    counts[field] += value
            elif kind == "llm/retry" and root:
                retries += 1
            elif kind == "turn/end" and root:
                reason = data.get("reason") if isinstance(data.get("reason"), dict) else {}
                error = reason.get("error") if isinstance(reason.get("error"), dict) else {}
                status = error.get("status")
                ends.append({"kind": reason.get("kind") if isinstance(reason.get("kind"), str) else None,
                             "code": error.get("code") if isinstance(error.get("code"), str) and len(error["code"]) <= 64 else None,
                             "status": status if type(status) is int and 100 <= status <= 599 else None})

        size = _appended(path, before.get(identifier), take)
        if root:
            through = size
    return {"usage": usage, "ends": ends, "retries": retries, "log_through": through}


def total_usage(by_model):
    if not by_model:
        return None
    totals = dict.fromkeys(_USAGE.values(), 0)
    for counts in by_model.values():
        for field, value in counts.items():
            totals[field] += value
    return totals


def failure_from(facts):
    """(failure code, diagnostic) from the root's last turn end, or (None, None)."""
    last = facts["ends"][-1] if facts and facts["ends"] else None
    if last is None or last["kind"] != "error":
        return None, None
    diagnostic = {"phase": "prompt", "reason": DIAGNOSTIC_REASONS.get(last["code"], "provider_error")}
    if last["status"] is not None and 400 <= last["status"] <= 599:
        diagnostic["http_status"] = last["status"]
    return FAILURE_CODES.get(last["code"], "native_provider_error"), diagnostic


# --- one call ----------------------------------------------------------------

async def start(cwd, environment, home, *, on_update=None, permission="plan"):
    patch = write_patch(home)
    process = await asyncio.create_subprocess_exec(
        adapters.find_dsh(), "--profile", "acp", "--patch", str(patch), cwd=cwd, env=environment,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, start_new_session=True)
    # dsh's own sandbox holds read-only and workspace-write; an escalation it
    # asks about is refused once, and Full Access never asks (approved if it did).
    return process, ACPConnection(process, on_update=on_update, permission=permission, sandboxed=False)


def _option_values(options, identifier):
    for option in options if isinstance(options, list) else ():
        if isinstance(option, dict) and option.get("id") == identifier:
            values = []
            for entry in option.get("options", []):
                if isinstance(entry, dict) and isinstance(entry.get("options"), list):
                    values += [item.get("value") for item in entry["options"] if isinstance(item, dict)]
                elif isinstance(entry, dict):
                    values.append(entry.get("value"))
            return values
    return []


def not_started(error, permission):
    error.native_execution = {"agent": "dsh", "permission": permission, "never_started": True,
                              "tool_calls": 0, "tool_results": 0, "side_effects_possible": False,
                              "cleanup_confirmed": True, "exit_code": None, "receipt_path": None}
    return error


class _DshTurn:
    """dsh's own steps of one call; ``acp_client.run_turn`` does the rest."""
    agent, auth_method, session_pattern, load_fallback = "dsh", "api_key", _SESSION, False

    def __init__(self, cwd, environment, home, *, model, effort, permission, updates, on_update):
        self.cwd, self.environment, self.home = cwd, environment, home
        self.model, self.effort, self.permission = model, effort, permission
        self.updates, self.on_update = updates, on_update
        self.before, self.facts, self.by_model = None, None, {}

    async def launch(self):
        return await start(self.cwd, self.environment, self.home, on_update=self.on_update, permission=self.permission)

    async def initialize(self, connection):
        return await initialize(connection)

    async def configure(self, connection, session_id, session, resumed):
        options = session.get("configOptions")
        if model_value(self.model) not in _option_values(options, "model"):
            raise ACPError("runtime_model_unavailable")
        await connection.request("session/set_config_option", {"sessionId": session_id, "configId": "model",
                                                               "value": model_value(self.model)})
        if self.effort is not None:
            await connection.request("session/set_config_option", {"sessionId": session_id,
                                                                   "configId": "reasoning_effort", "value": self.effort})

    async def before_prompt(self, session_id):
        # A new session's log appears with its first event; zero is its start.
        self.before = await asyncio.to_thread(log_offsets, self.home, session_id, self.cwd)

    async def prove(self, session_id):
        # Close flushes persistence; only then does the log prove the turn.
        self.facts = await asyncio.to_thread(turn_facts, self.home, session_id, self.cwd, self.before)
        if not self.facts["ends"] or self.facts["ends"][-1]["kind"] != "completed":
            raise ACPError("native_turn_unconfirmed")
        return {"turns": len(self.facts["ends"]), "log_offset": self.before.get(session_id, (None, 0))[1],
                "log_through": self.facts["log_through"]}

    async def settle(self, result, diagnostic, session_id, prompt_sent):
        if self.facts is None and prompt_sent and self.before is not None:
            try:
                self.facts = await asyncio.to_thread(turn_facts, self.home, session_id, self.cwd, self.before)
            except (OSError, ValueError, RuntimeError):
                self.facts = None  # usage stays unknown; never a guess
        if diagnostic is not None and self.facts is not None:
            code, typed = failure_from(self.facts)
            if code is not None:
                result["failure_code"] = code
                diagnostic = {**diagnostic, **typed}
        diagnostic = safe_failure_diagnostic(diagnostic) if diagnostic is not None else None
        self.by_model = self.facts["usage"] if self.facts is not None else {}
        return diagnostic

    def receipt(self, session_id, proof, clean, diagnostic):
        return {"type": "dsh_native_turn", "session_id": session_id, "model": self.model,
                "permission": self.permission, "dsh_permission_mode": PERMISSION_MODES[self.permission], "proof": proof,
                "tool_calls": len(self.updates.tools), "tool_results": self.updates.tool_results,
                "provider_retries": self.facts["retries"] if self.facts is not None else None,
                "cleanup_confirmed": clean, "failure_diagnostic": diagnostic}

    def on_cancelled(self, error):
        error.api_usage = {"by_model": self.by_model}

    def finish(self, result):
        result.update(usage=total_usage(self.by_model), api_usage={"by_model": self.by_model, "model": self.model})


async def invoke_native(prompt, cwd, session_id=None, timeout=None, *, permission="plan",
                        response_schema=None, runtime_settings=None, on_activity=None,
                        receipt_dir=None, progress_file=None, on_process=None, context_file=None):
    cwd = acp_client.check_call(prompt, cwd, session_id, timeout, permission,
                                permissions=PERMISSION_MODES, session_pattern=_SESSION)
    settings = acp_client.runtime_settings_of(runtime_settings)
    prompt = acp_client.with_response_schema(prompt, response_schema)
    endpoint = adapters.bound_api_endpoint("dsh")
    home = adapters.bound_account_home("dsh")
    # A dsh partner always runs on its own key in its own home; nothing starts without them.
    if endpoint is None or home is None:
        raise not_started(adapters.ApiKeyUnavailable("api_key_unavailable"), permission)
    model = settings.get("model") or endpoint.default_model
    effort = settings.get("effort")
    if effort is not None and effort not in EFFORTS:
        raise not_started(ACPError("runtime_effort_unsupported"), permission)
    try:
        key_environment = adapters.api_key_environment("dsh")
    except adapters.ApiKeyUnavailable as error:
        raise not_started(error, permission) from None
    secret = next(iter(key_environment.values()))
    # Full access inherits the host's environment as a terminal would, minus what
    # selects another account; the user's own DEEPSEEK_* and DSH_* never pass.
    environment = {**adapters._environment(inherit=permission == "full_access"), **key_environment, "DSH_PERMISSION_MODE": PERMISSION_MODES[permission]}
    if progress_file is not None:
        environment[job_progress.ENVIRONMENT_VARIABLE] = str(progress_file)
    if context_file is not None:
        environment[job_progress.CONTEXT_ENVIRONMENT_VARIABLE] = str(context_file)

    updates = DshTurnUpdates(on_activity)

    async def scrubbed(params):
        # The one place the key is taken out: everything dsh sends (message
        # chunks, tool input and output, a permission question) passes here
        # before anything reads it, so the reply text, events, progress and
        # questions built from it are clean by construction. dsh commits each
        # text block whole, so a key never arrives split across two updates.
        await updates(adapters.scrub_secret(params, secret))

    hooks = _DshTurn(cwd, environment, home, model=model, effort=effort, permission=permission,
                     updates=updates, on_update=scrubbed)
    return await acp_client.run_turn(hooks, prompt, cwd, session_id, timeout, permission=permission,
                                     updates=updates, receipt_dir=receipt_dir, on_process=on_process)


def delete_owned_session(target):
    """Delete one room-owned session and its subagents from the partner's own DSH_HOME.

    dsh's ACP has no delete; these files live in a home Beanest created for
    this partner, so removing them is the tool's own data going with the room.
    """
    home, session_id = target.get("account_home"), target.get("session_id")
    if (target.get("shared_room_ids") != [] or not isinstance(session_id, str) or _SESSION.fullmatch(session_id) is None
            or not isinstance(home, str) or not Path(home).is_absolute()):
        return "pending"
    owned = {cwd for cwd in target.get("owned_cwds", []) if isinstance(cwd, str)}
    logs = session_logs(home)
    root = logs.get(session_id)
    if root is None:
        return "already_missing"
    if root[1].get("cwd") not in owned:
        return "pending"
    tree = session_tree(home, session_id, root[1]["cwd"])
    try:
        for identifier, path in tree.items():
            shutil.rmtree(path.parent)
            cache = Path(home) / "storages" / "session_projcache" / "sessions" / (identifier + ".json")
            if cache.is_file() and not cache.is_symlink():
                cache.unlink()
    except OSError:
        return "pending"
    return "provider_managed_deleted"
