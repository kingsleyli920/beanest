"""Kimi Code's native ACP transport and non-secret managed-route projection.

The provider configuration is read only to select its existing managed OAuth
route. Credentials and raw configuration never leave this module.
"""
from __future__ import annotations

import asyncio
import hashlib
import math
import os
from pathlib import Path
import re
import stat
import tomllib

from . import acp_client, adapters, job_progress
# Shared ACP client parts, still importable from here.
from .acp_client import ACPConnection, ACPError, TurnUpdates, safe_failure_diagnostic  # noqa: F401


_SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_MODEL = re.compile(r"kimi-code/[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_ENDPOINT = "https://api.kimi.com/coding/v1"
_MAX_CONFIG_BYTES = 2 * 1024 * 1024


def _provider_overrides(provider):
    environment = provider.get("env", {})
    headers = provider.get("custom_headers", {})
    if not isinstance(environment, dict) or not isinstance(headers, dict):
        return True
    # Only actual routing/authentication overrides matter. User-agent and
    # unrelated native configuration remain owned by Kimi Code.
    endpoint = environment.get("KIMI_BASE_URL")
    return (bool(environment.get("KIMI_API_KEY"))
            or bool(endpoint and (not isinstance(endpoint, str) or endpoint.rstrip("/") != _ENDPOINT))
            or any(isinstance(key, str) and key.lower() in {"authorization", "x-api-key", "api-key"} and bool(value)
                   for key, value in headers.items()))


def managed_configuration(path=None):
    """Project only safe metadata; model auth/endpoint overrides are excluded.

    Kimi resolves model credentials before provider credentials. A managed
    alias alone is therefore insufficient; the selected alias must inherit
    the official managed provider without a model-level credential override.
    """
    unavailable = {"state": "unavailable", "reason": "auth_unconfirmed", "models": [], "default_model": None}
    path = Path(path) if path is not None else adapters.native_home("kimi") / "config.toml"
    try:
        with path.open("rb") as stream:
            raw = stream.read(_MAX_CONFIG_BYTES + 1)
        if len(raw) > _MAX_CONFIG_BYTES:
            return unavailable
        config = tomllib.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError):
        return unavailable
    providers, models = config.get("providers"), config.get("models")
    if not isinstance(providers, dict) or not isinstance(models, dict):
        return unavailable
    provider = providers.get("managed:kimi-code")
    endpoint = provider.get("base_url") if isinstance(provider, dict) else None
    if (not isinstance(provider, dict) or provider.get("type") != "kimi"
            or not isinstance(endpoint, str) or endpoint.rstrip("/") != _ENDPOINT
            or not provider.get("oauth")
            or any(provider.get(key) for key in ("api_key", "api_key_env")) or _provider_overrides(provider)):
        return unavailable
    result = []
    for identifier, model in models.items():
        if (not isinstance(identifier, str) or _MODEL.fullmatch(identifier) is None
                or not isinstance(model, dict) or model.get("provider") != "managed:kimi-code"
                or any(model.get(key) for key in ("api_key", "api_key_env", "oauth", "base_url", "provider_id"))):
            continue
        efforts = model.get("support_efforts", [])
        if not isinstance(efforts, list) or any(not isinstance(value, str) or re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", value) is None for value in efforts):
            efforts = []
        default_effort = model.get("default_effort")
        name = model.get("display_name", identifier)
        result.append({"id": identifier, "name": name if isinstance(name, str) and len(name) <= 200 else identifier,
                       "efforts": list(dict.fromkeys(efforts)),
                       "default_effort": default_effort if default_effort in efforts else None,
                       "is_default": identifier == config.get("default_model")})
    default = next((item["id"] for item in result if item["is_default"]), None)
    return {"state": "ready" if default is not None else "unavailable", "reason": None if default else "auth_unconfirmed",
            "models": result, "default_model": default}


READ_ONLY_PERMISSIONS = frozenset({"plan", "read_only"})
SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")


def _resolved(path):
    return os.path.realpath(os.path.expanduser(str(path)))


def write_sandbox(environment, cwd, progress_file=None):
    """sandbox-exec arguments that let Kimi and its commands write only outside the user's files.

    Writable: Kimi's own home (sessions, logs), temporary directories, user
    caches and the job's progress channel. Every other write fails in the
    operating system for Kimi and every command it starts, and the working
    folder stays read-only even when it lies under a temporary directory.
    Paths travel as parameters, never inside the profile text.
    """
    home = environment.get(adapters.ACCOUNT_HOME_VARIABLES["kimi"]) or adapters.native_home("kimi")
    writable = [home, Path.home() / ".cache", Path.home() / "Library" / "Caches"]
    temporary = environment.get("TMPDIR")
    if temporary:
        writable.append(temporary)
    if progress_file is not None:
        writable.append(Path(progress_file).parent)
    writable = list(dict.fromkeys(_resolved(path) for path in writable))
    rules = " ".join(f'(subpath (param "W{index}"))' for index in range(len(writable)))
    profile = ("(version 1) (allow default) (deny file-write*) "
               f'(allow file-write* (subpath "/dev") (subpath "/private/tmp") (subpath "/private/var/folders") {rules}) '
               '(deny file-write* (subpath (param "PROJECT")))')
    arguments = [str(SANDBOX_EXEC), "-D", f"PROJECT={_resolved(cwd)}"]
    for index, path in enumerate(writable):
        arguments += ["-D", f"W{index}={path}"]
    return arguments + ["-p", profile]


async def start(cwd, *, on_update=None, permission="plan", progress_file=None, sandbox=False, context_file=None):
    """sandbox: run read-only calls under the write-denying sandbox so their tools may run.

    A full access call inherits the host's environment as a terminal would,
    minus what selects another account; every other start keeps the essentials.
    """
    environment = adapters._environment(inherit=permission == "full_access")
    if progress_file is not None:
        environment[job_progress.ENVIRONMENT_VARIABLE] = str(progress_file)
    if context_file is not None:
        # Read only: the write-denying sandbox lets every process read anywhere.
        environment[job_progress.CONTEXT_ENVIRONMENT_VARIABLE] = str(context_file)
    sandboxed = sandbox and permission in READ_ONLY_PERMISSIONS and SANDBOX_EXEC.is_file()
    prefix = write_sandbox(environment, cwd, progress_file) if sandboxed else []
    process = await asyncio.create_subprocess_exec(
        *prefix, adapters.find_kimi(), "acp", cwd=cwd, env=environment,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, start_new_session=True)
    connection = ACPConnection(process, on_update=on_update, permission=permission, sandboxed=sandboxed)
    return process, connection


async def initialize(connection):
    return await acp_client.initialize(connection, authenticate="login")


async def status(cwd, *, timeout=15):
    """No prompt or session is created for an explicit account check."""
    configuration = managed_configuration()
    if configuration["state"] != "ready":
        return {"ready": False, "version": None}
    process, connection, owned = None, None, {}
    from .native_adapters import _cleanup, _processes, _remember, _settle_cleanup
    try:
        process, connection = await start(cwd)
        _remember(process.pid, owned, await asyncio.to_thread(_processes))
        result = await asyncio.wait_for(initialize(connection), timeout)
        version = result.get("agentInfo", {}).get("version")
        if not isinstance(version, str) or re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}(?:[-+][A-Za-z0-9.]+)?", version) is None:
            raise ACPError("native_protocol_invalid")
    finally:
        async def cleanup():
            if connection is not None:
                await connection.close()
            return await _cleanup(process, owned) if process is not None else True
        clean, interrupted = await _settle_cleanup(cleanup())
        if interrupted:
            raise asyncio.CancelledError()
        if not clean:
            raise ACPError("native_cleanup_unconfirmed")
    return {"ready": True, "version": version}


_USAGE_FIELDS = {"inputOther": "input_tokens", "output": "output_tokens",
                 "inputCacheRead": "cache_read_input_tokens", "inputCacheCreation": "cache_creation_input_tokens"}


def session_wire(cwd, session_id, *, home=None):
    """The wire of one session under the profile's Kimi home (bound or explicit)."""
    if not isinstance(session_id, str) or _SESSION.fullmatch(session_id) is None:
        raise ACPError("native_session_identity_mismatch")
    normalized = str(cwd).replace("\\", "/").rstrip("/")
    base = normalized.rsplit("/", 1)[-1].lower()
    slug = re.sub(r"[^a-z0-9._-]+", "-", base).strip("-")[:40].strip("-")
    if slug in {"", ".", ".."}:
        slug = "workspace"
    key = "wd_" + slug + "_" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]
    return adapters.native_home("kimi", home) / "sessions" / key / session_id / "agents/main/wire.jsonl"


def wire_offset(path):
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None, 0
    if not stat.S_ISREG(info.st_mode):
        raise ACPError("native_turn_unconfirmed")
    return (info.st_dev, info.st_ino), info.st_size


def completed_turn(path, initial):
    """Read only newly appended typed records of this exact owned session.

    How much a turn wrote is not evidence against it: a long turn is read to
    its end, one record at a time, however far the wire grew.
    """
    identity, offset = initial
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or identity is not None and identity != (info.st_dev, info.st_ino)
                or info.st_size < offset):
            raise ACPError("native_turn_unconfirmed")
        stream.seek(offset)
        started, ended, prompts = [], [], 0
        while raw := stream.readline():
            if not raw.endswith(b"\n"):
                raise ACPError("native_turn_unconfirmed")
            row = adapters._strict_json(raw)
            if not isinstance(row, dict):
                raise ACPError("native_turn_unconfirmed")
            # 0.34's per-agent file omits agentId; newer releases include it.
            # The exact /agents/main/ path supplies the old format's scope.
            if row.get("agentId") not in {None, "main"}:
                continue
            kind, turn = row.get("type"), row.get("turnId")
            if kind == "turn.prompt":
                prompts += 1
            if kind in {"turn.started", "turn.ended"}:
                if type(turn) is not int or turn < 0:
                    raise ACPError("native_turn_unconfirmed")
                if kind == "turn.started":
                    started.append(turn)
                else:
                    ended.append((turn, row.get("reason")))
        if (len(ended) != 1 or ended[0][1] != "completed"
                or not (prompts == 1 and (not started or started == [ended[0][0]])
                        or prompts == 0 and started == [ended[0][0]])):
            raise ACPError("native_turn_unconfirmed")
        return {"turn_id": ended[0][0], "reason": "completed", "wire_offset": offset, "wire_through": info.st_size}


def failed_turn_diagnostic(path, initial):
    """Project only a newly appended failed turn; never export provider text.

    This is diagnostic evidence, not completion proof or retry authorization.
    In particular a compaction failure occurs after session/prompt was sent.
    """
    identity, offset = initial
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or identity is not None and identity != (info.st_dev, info.st_ino)
                    or info.st_size < offset):
                return None
            stream.seek(offset)
            prompts, ends, compacting = 0, [], False
            while raw := stream.readline():
                if not raw.endswith(b"\n"):
                    return None
                row = adapters._strict_json(raw)
                if not isinstance(row, dict):
                    return None
                if row.get("agentId") not in {None, "main"}:
                    continue
                kind = row.get("type")
                if kind == "turn.prompt":
                    prompts += 1
                elif kind == "full_compaction.begin":
                    compacting = True
                elif kind in {"full_compaction.end", "full_compaction.complete"}:
                    compacting = False
                elif kind == "llm.request" and row.get("kind") in {"compaction", "full_compaction", "loop"}:
                    compacting = row["kind"] in {"compaction", "full_compaction"}
                elif kind == "turn.ended":
                    ends.append(row)
        if prompts != 1 or len(ends) != 1 or ends[0].get("reason") != "failed":
            return None
        error = ends[0].get("error")
        if not isinstance(error, dict):
            return None
        if error.get("code") == "compaction.failed" and isinstance(error.get("cause"), dict):
            # Compaction wraps the typed provider refusal; classify that cause.
            error = error["cause"]
        details = error.get("details")
        status = details.get("statusCode") if isinstance(details, dict) else None
        result = {"phase": "compaction" if compacting else "prompt", "reason": "provider_error"}
        if type(status) is int and 400 <= status <= 599:
            result["http_status"] = status
        message = error.get("message", "")
        if (status == 403 and isinstance(message, str) and "current plan" in message.lower()
                and "supports" in message.lower() and "context" in message.lower()
                and ("upgrade" in message.lower() or "higher" in message.lower())):
            result["reason"] = "provider_context_limit"
        elif (error.get("code") == "provider.api_error" and error.get("name") == "APIProviderQuotaExhaustedError"
                and status == 429 and error.get("retryable") is False):
            result["reason"] = "provider_quota_exhausted"
        elif error.get("code") == "provider.auth_error":
            result["reason"] = "provider_auth_error"
        return result
    except (OSError, ValueError, UnicodeError, RecursionError):
        return None


def failed_turn_message(path, initial):
    """What Kimi itself said when this call's turn failed, or None.

    The user reads it in the room as Kimi's own message, as they would in
    Kimi's terminal: "your subscription does not have access" tells them what
    to do, where an error code only tells them something went wrong.
    """
    identity, offset = initial
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or identity is not None and identity != (info.st_dev, info.st_ino)
                    or info.st_size < offset):
                return None
            stream.seek(offset)
            message = None
            while raw := stream.readline():
                if not raw.endswith(b"\n") or b'"turn.ended"' not in raw:
                    continue
                row = adapters._strict_json(raw)
                if (isinstance(row, dict) and row.get("type") == "turn.ended" and row.get("agentId") in {None, "main"}
                        and row.get("reason") == "failed" and isinstance(row.get("error"), dict)):
                    error = row["error"]
                    if error.get("code") == "compaction.failed" and isinstance(error.get("cause"), dict):
                        error = error["cause"]
                    message = error.get("message")
        if not isinstance(message, str):
            return None
        message = " ".join("".join(character if character.isprintable() else " " for character in message).split())
        return message[:1000] or None
    except (OSError, ValueError, UnicodeError, RecursionError):
        return None


def turn_usage(path, initial):
    """Token counts of this call's newly appended records, or None when unknown.

    Every model call is written up to three times with the same counts, so one
    kind of record is read: the usage ledger, else the step end, else the
    appended message. Best effort: a miss never touches the turn's result.
    """
    identity, offset = initial
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or identity is not None and identity != (info.st_dev, info.st_ino)
                    or info.st_size < offset):
                return None
            stream.seek(offset)
            sources = ([], {}, {})
            while raw := stream.readline():
                if not raw.endswith(b"\n"):
                    return None
                row = adapters._strict_json(raw)
                if not isinstance(row, dict):
                    return None
                if row.get("agentId") not in {None, "main"}:
                    continue
                event, message = row.get("event"), row.get("message")
                meta = message.get("meta") if isinstance(message, dict) else None
                if row.get("type") == "usage.record":
                    sources[0].append(row.get("usage"))
                elif row.get("type") == "context.append_loop_event" and isinstance(event, dict) and event.get("type") == "step.end":
                    if "usage" in event:
                        sources[1][event.get("messageId") or event.get("uuid") or len(sources[1])] = event["usage"]
                elif row.get("type") == "agent.message.appended" and isinstance(meta, dict) and "usage" in meta:
                    sources[2][meta.get("messageId") or len(sources[2])] = meta["usage"]
        calls = next((list(source.values() if isinstance(source, dict) else source) for source in sources if source), None)
        if calls is None:
            return None
        totals = dict.fromkeys(_USAGE_FIELDS.values(), 0)
        for usage in calls:
            if not isinstance(usage, dict) or not any(key in usage for key in _USAGE_FIELDS):
                return None
            for wire_name, field in _USAGE_FIELDS.items():
                value = usage.get(wire_name, 0)
                if type(value) is not int or value < 0:
                    return None
                totals[field] += value
        return totals
    except Exception:
        return None


# Kimi Code writes these when it summarizes a session's history to make room.
_COMPACTION_RECORDS = frozenset({"full_compaction.begin", "full_compaction.complete", "context.apply_compaction"})


def turn_context(path, initial):
    """{"compacted", "context_tokens"} for this call's newly appended records, or None when unknown.

    context_tokens is the last model call's whole input plus its output: what
    the session carries into its next call. Read from the same record kind
    turn_usage reads; if that kind sums a turn, the number is an upper bound.
    """
    identity, offset = initial
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or identity is not None and identity != (info.st_dev, info.st_ino)
                    or info.st_size < offset):
                return None
            stream.seek(offset)
            compacted, sources = False, ([], [], [])
            while raw := stream.readline():
                if not raw.endswith(b"\n"):
                    return None
                row = adapters._strict_json(raw)
                if not isinstance(row, dict):
                    return None
                if row.get("agentId") not in {None, "main"}:
                    continue
                kind, event, message = row.get("type"), row.get("event"), row.get("message")
                meta = message.get("meta") if isinstance(message, dict) else None
                if kind in _COMPACTION_RECORDS or kind == "llm.request" and row.get("kind") in {"compaction", "full_compaction"}:
                    compacted = True
                elif kind == "usage.record":
                    sources[0].append(row.get("usage"))
                elif kind == "context.append_loop_event" and isinstance(event, dict) and event.get("type") == "step.end":
                    sources[1].append(event.get("usage"))
                elif kind == "agent.message.appended" and isinstance(meta, dict) and "usage" in meta:
                    sources[2].append(meta["usage"])
        calls = next((source for source in sources if source), None)
        tokens = None
        if calls is not None and isinstance(calls[-1], dict):
            values = [calls[-1].get(name, 0) for name in ("inputOther", "inputCacheRead", "inputCacheCreation", "output")]
            if all(type(value) is int and value >= 0 for value in values):
                tokens = sum(values)
        return {"compacted": compacted, "context_tokens": tokens}
    except Exception:
        return None


def context_limit_recovery_proof(cwd, session_id, **kwargs):
    """Prove one exact, failed compaction; never replay or discard its history."""
    return _failed_turn_recovery_proof(cwd, session_id, quota=False, **kwargs)


def quota_failure_recovery_proof(cwd, session_id, **kwargs):
    """Prove a typed quota failure at the exact owned work prompt and wire tail."""
    return _failed_turn_recovery_proof(cwd, session_id, quota=True, **kwargs)


def compaction_quota_recovery_proof(cwd, session_id, **kwargs):
    """Prove a typed quota refusal raised by this prompt's automatic compaction."""
    return _failed_turn_recovery_proof(cwd, session_id, quota=True, compaction=True, **kwargs)


def _quota_cleanup_footer(row, tasks, ended_at):
    """Recognize an owned process kill receipt, never a new native action.

    Kimi closes background processes after recording the failed turn. Only a
    process started inside this exact prompt may close here; its immutable
    identity must match and no terminal notification may remain queued.
    """
    if (row.get("type") != "task.terminated"
            or set(row) - {"type", "time", "agentId", "info", "outputTail"}
            or "outputTail" in row and not isinstance(row["outputTail"], str)):
        return False
    info = row.get("info")
    allowed = {"taskId", "description", "status", "detached", "startedAt", "endedAt", "stopReason",
               "terminalNotificationSuppressed", "timeoutMs", "kind", "command", "pid", "exitCode"}
    if (not isinstance(info, dict) or set(info) - allowed or info.get("kind") != "process"
            or info.get("status") != "killed" or info.get("terminalNotificationSuppressed") is not True
            or type(info.get("pid")) is not int or info["pid"] <= 0
            or type(info.get("exitCode")) is not int or info["exitCode"] == 0
            or "detached" in info and type(info["detached"]) is not bool
            or "timeoutMs" in info and (type(info["timeoutMs"]) not in {int, float}
                                        or not math.isfinite(info["timeoutMs"]))
            or not isinstance(info.get("taskId"), str) or not info["taskId"]
            or not isinstance(info.get("stopReason"), str)
            or type(info.get("endedAt")) not in {int, float} or not math.isfinite(info["endedAt"])
            or not ended_at <= info["endedAt"] <= row["time"]):
        return False
    previous = tasks.get(info["taskId"])
    if (not isinstance(previous, dict) or previous.get("status") != "running"
            or any(type(previous.get(key)) is not type(info.get(key)) or previous.get(key) != info.get(key)
                   for key in ("taskId", "kind", "description", "startedAt", "command", "pid", "detached", "timeoutMs"))
            or not isinstance(info.get("command"), str) or not isinstance(info.get("description"), str)
            or type(info.get("startedAt")) not in {int, float} or not math.isfinite(info["startedAt"])
            or info["startedAt"] > ended_at):
        return False
    del tasks[info["taskId"]]  # A duplicate terminal record is not fresh proof.
    return True


_TURN_RECORDS = frozenset({"token_counting.turn_recorded", "prompt.completed", "agent.message.appended",
                           "agent.turn.ended", "file_history.checkpoint"})


def _failed_turn_record(row, turn):
    """Kimi Code 2's record of the turn that just failed, written after it.

    It counts the turn's tokens, writes out the turn's own messages, closes the
    prompt and the turn (as failed) and checkpoints file history. Each describes
    what already happened in this turn, not a new action, and the batch is not
    in time order, so only its membership in the failed turn is checked.
    """
    kind = row.get("type")
    if kind not in _TURN_RECORDS or row.get("agentId") not in {None, "main"}:
        return False
    if "turnId" in row and row["turnId"] != turn:
        return False
    if kind == "agent.turn.ended" and row.get("outcome") != "failed":
        return False
    return kind != "prompt.completed" or row.get("reason") == "failed"


def _failed_turn_recovery_proof(cwd, session_id, *, claimed_at, finished_at, model, validate_prompt, quota, compaction=False):
    """Bind a failed turn to this owned prompt and the current wire tail.

    Quota proof may include matched background-process cleanup metadata. It
    never accepts a new action or proves private file effects safe; recovery
    still audits those independently. An old error elsewhere is not authority.
    No native text, prompt, request ID or authentication value is returned.
    """
    path = session_wire(cwd, session_id)
    if any(part.is_symlink() for part in (path, *path.parents)):
        return None
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            return None
        offset, prompts, failed, request, started = None, 0, None, None, False
        turn, prompt_sha256, started_turns = None, None, []
        tasks, ended_at, last_timestamp = {}, None, None
        digest = hashlib.sha256()
        while True:
            position = stream.tell()
            raw = stream.readline()
            if not raw:
                break
            if not raw.endswith(b"\n"):
                return None
            try:
                row = adapters._strict_json(raw)
            except (ValueError, UnicodeError, RecursionError):
                return None
            if not isinstance(row, dict):
                return None
            timestamp = row.get("time")
            if offset is not None and (type(timestamp) not in {int, float} or not math.isfinite(timestamp)):
                return None
            if offset is not None and (failed is not None and quota and _failed_turn_record(row, turn)
                                       or row.get("type") == "agent.message.appended" and row.get("agentId") is None):
                # Kimi Code 2 writes message records with their own times, slightly out of order.
                if not claimed_at * 1000 <= timestamp <= finished_at * 1000:
                    return None
                digest.update(raw)
                continue
            if offset is not None:
                if not claimed_at * 1000 <= timestamp <= finished_at * 1000 or timestamp < last_timestamp:
                    return None  # Every byte after the prompt belongs to this ordered attempt.
                last_timestamp = timestamp
            if type(timestamp) not in {int, float} or not claimed_at * 1000 <= timestamp <= finished_at * 1000:
                continue
            if offset is not None and failed is not None:
                if (not quota or row.get("agentId") not in {None, "main"}
                        or not _quota_cleanup_footer(row, tasks, ended_at)):
                    return None
                digest.update(raw)
                continue
            if row.get("agentId") not in {None, "main"}:
                continue
            kind = row.get("type")
            if kind == "turn.prompt":
                parts = row.get("input")
                if (not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], dict)
                        or parts[0].get("type") != "text" or not isinstance(parts[0].get("text"), str)
                        or not validate_prompt(parts[0]["text"])):
                    return None
                prompt_sha256 = hashlib.sha256(parts[0]["text"].encode()).hexdigest()
                prompts += 1
                offset, last_timestamp = position, timestamp
                digest.update(raw)
            elif offset is not None:
                digest.update(raw)
                if kind == "full_compaction.begin":
                    started = True
                elif kind == "llm.request":
                    request = row
                elif kind == "turn.started":
                    started_turns.append(row.get("turnId"))
                elif kind == "task.started":
                    task_info = row.get("info")
                    if isinstance(task_info, dict) and isinstance(task_info.get("taskId"), str):
                        if task_info["taskId"] in tasks:
                            return None
                        started_at = task_info.get("startedAt")
                        valid_time = (type(started_at) in {int, float} and math.isfinite(started_at)
                                      and claimed_at * 1000 <= started_at <= timestamp)
                        tasks[task_info["taskId"]] = task_info if valid_time else None
                elif kind == "task.terminated":
                    task_info = row.get("info")
                    if isinstance(task_info, dict):
                        tasks.pop(task_info.get("taskId"), None)
                elif kind == "turn.ended":
                    failed, turn = row.get("reason") == "failed", row.get("turnId")
                    ended_at = timestamp
        compacting = compaction or not quota
        if (prompts != 1 or (compacting and not started) or not failed or type(turn) is not int or started_turns not in ([], [turn]) or not isinstance(request, dict)
                or request.get("kind") not in ({"compaction", "full_compaction"} if compacting else {"loop"})
                or request.get("modelAlias") != model):
            return None
        diagnostic = failed_turn_diagnostic(path, ((info.st_dev, info.st_ino), offset))
        expected = ({"phase": "compaction" if compaction else "prompt", "reason": "provider_quota_exhausted", "http_status": 429} if quota else
                    {"phase": "compaction", "reason": "provider_context_limit", "http_status": 403})
        if diagnostic != expected:
            return None
        after = os.fstat(stream.fileno())
        if (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
            return None
        return {"sha256": digest.hexdigest(), "prompt_sha256": prompt_sha256, "wire_offset": offset, "wire_through": info.st_size,
                "turn_id": turn, "diagnostic": diagnostic}


async def set_session_mode(connection, session_id, mode, resumed):
    """Kimi Code 2 reports a resumed plan-mode session as default, then refuses plan.

    Going through default first gets the same mode back. Nothing has been sent
    to the model yet, so the brief change cannot affect a turn.
    """
    params = {"sessionId": session_id, "modeId": mode}
    try:
        await connection.request("session/set_mode", params)
    except ACPError as error:
        if not (resumed and mode == "plan" and getattr(error, "rpc_code", None) == -32603):
            raise
        await connection.request("session/set_mode", {**params, "modeId": "default"})
        await connection.request("session/set_mode", params)


class _KimiTurn:
    """Kimi Code's own steps of one call; ``acp_client.run_turn`` does the rest."""
    agent, auth_method, session_pattern, load_fallback = "kimi", "kimi-code", _SESSION, True

    def __init__(self, cwd, *, model, effort, permission, updates, progress_file, sandbox, context_file=None):
        self.cwd, self.model, self.effort, self.permission = cwd, model, effort, permission
        self.updates, self.progress_file, self.sandbox = updates, progress_file, sandbox
        self.context_file = context_file
        self.path, self.before, self.usage, self.said = None, None, None, None
        self.context = None

    async def launch(self):
        return await start(self.cwd, on_update=self.updates, permission=self.permission,
                           progress_file=self.progress_file, sandbox=self.sandbox, context_file=self.context_file)

    async def initialize(self, connection):
        return await initialize(connection)

    async def configure(self, connection, session_id, session, resumed):
        await connection.request("session/set_model", {"sessionId": session_id, "modelId": self.model})
        if self.effort is not None:
            await connection.request("session/set_config_option", {"sessionId": session_id, "configId": "thinking", "value": self.effort})
        # Kimi Code 2's "auto" is its Never Ask mode; its "yolo" still asks before
        # risky commands such as rm -rf (whatever the ACP mode descriptions say).
        mode = {"plan": "plan", "read_only": "plan", "full_access": "auto", "workspace_write": "auto"}[self.permission]
        await set_session_mode(connection, session_id, mode, resumed)

    async def before_prompt(self, session_id):
        self.path = session_wire(self.cwd, session_id)
        self.before = wire_offset(self.path)

    async def prove(self, session_id):
        # Kimi's durable writer may flush after the ACP response. Closing the
        # session and awaiting normal EOF/exit is the native flush boundary;
        # the original offset still limits this proof to the current turn.
        return completed_turn(self.path, self.before)

    async def settle(self, result, diagnostic, session_id, prompt_sent):
        if diagnostic is not None and prompt_sent and self.path is not None and self.before is not None:
            wire_failure = failed_turn_diagnostic(self.path, self.before)
            if wire_failure is not None:
                diagnostic = safe_failure_diagnostic({**diagnostic, **wire_failure})
        if prompt_sent and self.path is not None and self.before is not None:
            self.usage = turn_usage(self.path, self.before)
            self.said = failed_turn_message(self.path, self.before)
            self.context = turn_context(self.path, self.before)
        if diagnostic is not None and diagnostic.get("reason") == "provider_quota_exhausted" and result["status"] == "failed":
            result["failure_code"] = "subscription_limit_reached"
        return diagnostic

    def receipt(self, session_id, proof, clean, diagnostic):
        return {"type": "kimi_native_turn", "session_id": session_id,
                "model": self.model, "permission": self.permission, "proof": proof,
                "tool_calls": len(self.updates.tools), "tool_results": self.updates.tool_results,
                "cleanup_confirmed": clean, "failure_diagnostic": diagnostic}

    def on_cancelled(self, error):
        pass

    def finish(self, result):
        result["usage"] = self.usage
        if self.context is not None:
            result["context_compacted"] = self.context["compacted"]
            if self.context["context_tokens"] is not None:
                result["context_tokens"] = self.context["context_tokens"]
        # A turn Kimi refused has no answer; what it said instead is its message.
        if result["status"] == "failed" and self.said:
            # Kimi's own words about why it refused, apart from any model
            # output: the room shows them even where a failed call's text is
            # otherwise dropped (a team task's half-written reply).
            result["provider_said"] = self.said
            if not result.get("text"):
                result["text"] = self.said


async def invoke_native(prompt, cwd, session_id=None, timeout=None, *, permission="plan",
                        response_schema=None, runtime_settings=None, on_activity=None,
                        receipt_dir=None, progress_file=None, sandbox=False, on_process=None, context_file=None):
    cwd = acp_client.check_call(prompt, cwd, session_id, timeout, permission,
                                permissions={"plan", "full_access", "read_only", "workspace_write"},
                                session_pattern=_SESSION)
    configuration = managed_configuration()
    settings = acp_client.runtime_settings_of(runtime_settings)
    model = settings.get("model") or configuration["default_model"]
    selected = next((item for item in configuration["models"] if item["id"] == model), None)
    if selected is None:
        raise ACPError("native_auth_unconfirmed")
    effort = settings.get("effort")
    if effort is not None and effort not in selected["efforts"]:
        raise ACPError("runtime_effort_unsupported")
    prompt = acp_client.with_response_schema(prompt, response_schema)
    updates = TurnUpdates(on_activity)
    hooks = _KimiTurn(cwd, model=model, effort=effort, permission=permission, updates=updates,
                      progress_file=progress_file, sandbox=sandbox, context_file=context_file)
    return await acp_client.run_turn(hooks, prompt, cwd, session_id, timeout, permission=permission,
                                     updates=updates, receipt_dir=receipt_dir, on_process=on_process)


async def delete_owned_session(target, *, timeout=15):
    """Official deletion of one recorded room-owned session, without a prompt.

    The session lives in the home it was created in; a frozen target names a
    Beanest profile home, otherwise it is the local Kimi login.
    """
    home = target.get("account_home")
    if home is not None and (not isinstance(home, str) or not Path(home).is_absolute()):
        return "pending"
    with adapters.account_home("kimi", home):
        return await _delete_owned_session(target, timeout=timeout)


async def _delete_owned_session(target, *, timeout=15):
    from .native_adapters import _processes, _remember, _settle_cleanup
    session_id = target.get("session_id")
    if target.get("shared_room_ids") != [] or _SESSION.fullmatch(session_id or "") is None:
        return "pending"
    roots = []
    for cwd in target.get("owned_cwds", []):
        if not isinstance(cwd, str) or not Path(cwd).is_absolute():
            return "pending"
        root = session_wire(cwd, session_id).parents[2]
        if root.exists() or root.is_symlink():
            if root.is_symlink() or not root.is_dir():
                return "pending"
            roots.append((cwd, root))
    if not roots:
        return "already_missing"
    if len(roots) != 1:
        return "pending"
    cwd, root = roots[0]
    process, connection, owned = None, None, {}
    deleted = False
    try:
        process, connection = await start(cwd)
        _remember(process.pid, owned, await asyncio.to_thread(_processes))
        await asyncio.wait_for(initialize(connection), timeout)
        await asyncio.wait_for(connection.request("session/delete", {"sessionId": session_id}), timeout)
        deleted = not root.exists()
    except (OSError, RuntimeError, asyncio.TimeoutError):
        pass
    finally:
        clean, interrupted = await _settle_cleanup(acp_client.release(process, connection, owned))
        if interrupted:
            raise asyncio.CancelledError()
    return "provider_managed_deleted" if deleted and clean else "pending"
