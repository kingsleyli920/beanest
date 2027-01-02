"""Bounded peer conversations over dedicated, text-only local CLI sessions."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import itertools
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import threading
import time
from uuid import uuid4
from urllib.parse import unquote, urlsplit

from . import adapters
from . import parallel_sessions
from .parallel_sessions import is_lane, partner_of
from . import baseline_packs, job_progress, machine_state, native_adapters, native_workspace, private_trees, session_context
from . import room_projection, room_media, git_status, code_delivery, system_boot
from .agent_registry import AgentRegistry, bean_styles, bounded_session_id, default_registry, safe_agent_id, safe_member_id
from .execution_policy import seconds_available, deadline_reached, task_settled
from .stop_policy import BY_HOST, continues_after_recovery_audit, continues_automatically, host_block_recoverable
from .room_store import PROJECT_MODES, WORK_MODES, MAX_INSPECTION_CONTEXT_BYTES, NATIVE_RECOVERY_ERRORS, NATIVE_METADATA_ERROR, RoomError, RoomStore, checked_id, checked_text, checked_message, checked_target, checked_lifecycle_action
from .project_workspace import ProjectWorkspace, ProjectWorkspaceError, project_digest
from .project_catalog import ProjectCatalog, ProjectCatalogError
from .project_edits import ProjectEditError, expand_edits
from . import folder_workspace
from .folder_workspace import FolderWorkspace, project_metadata, project_state
from .folder_protocol import FOLDER_INSTRUCTION, prompt_context, validate_request
from .partner_manager import PartnerManager, PartnerError, unavailable_discovery
from .native_setup import NATIVE_IDS, native_spec_supported
from .collaboration_view import collaboration_view
from .team_store import _COMMAND_FIELDS, _paths as _task_paths
from .room_contract import OPTIONAL_COMMAND_FIELDS, without_empty_ask
from .native_outcome import (CONNECTION_LOST, FORMAT_ERRORS, NATIVE_PREFLIGHT_FAILED, PARTNER_ACCOUNT_REFUSED, confinable_failure, preflight_failed,
                             prompt_never_sent, reply_call_died, resumable_after_outage)
from . import network_state
from .runtime_settings import PERMISSIONS, RuntimeSettingsError, normalized_settings, configuration_update, validate_choices, read_only, native_permission, call_choice
from .reply_language import language_of
from .room_prompts import (RoomPromptMixin, CONTEXT_DIRECTORY, EXTERNAL_SOURCE_INSTRUCTION, NATIVE_PROGRESS_INSTRUCTION, ROUND_HANDOFF_INSTRUCTION,
                           TASK_HANDOFF_INSTRUCTION, _BLOCK_PROTOCOL, _DIRECTED_CONTEXT_INSTRUCTION, _direct_updates, _excerpt,
                           _prompt_context, _work_mode_instruction)  # names re-exported for callers of this module


_SECRET = re.compile(
    r"\bBearer\s+[A-Za-z0-9._~+/-]+=*|\bsk-[A-Za-z0-9_-]{12,}|"
    r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+|"
    r"\b(?:[A-Z_]*(?:API_KEY|AUTH_TOKEN|ACCESS_TOKEN|REFRESH_TOKEN)|"
    r"apiKey|accessToken|refreshToken|clientSecret)\s*[:=]\s*"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)", re.IGNORECASE)
_FAILURES = {"deadline_exceeded", "process_or_output_failure", "cli_nonzero_exit",
             "unexpected_tool_event", "protocol_turn_incomplete", "unknown_provider_error",
             "subscription_limit_reached", "native_no_progress", "native_protocol_invalid",
             "native_cleanup_unconfirmed", "native_side_effects_unconfirmed", "native_progress_unconfirmed"}
_FAILURES.update(NATIVE_RECOVERY_ERRORS)
_FAILURES.update({"native_auth_unconfirmed", "native_provider_error", "native_turn_unconfirmed",
                  "native_turn_incomplete", "native_tool_unpaired", "native_permission_required",
                  "empty_response", "invalid_response_json", "output_limit", NATIVE_PREFLIGHT_FAILED,
                  # A pay-per-use partner's key was refused, or its provider kept rate limiting after its own retries.
                  "api_key_rejected", "provider_rate_limited"})


PROGRESS_POLL_SECONDS = 15
# How often a running call's machine is looked at, and how old a look may be for a call's prompt (machine_state).
MACHINE_POLL_SECONDS = 60
MACHINE_FRESH_SECONDS = 30
# A native call that failed before its prompt was sent is retried in place,
# this many times, after this pause.
_PREFLIGHT_RETRIES = 1
_PREFLIGHT_RETRY_DELAY_SECONDS = 2
# A provider still rate limiting after the tool's own retries gets one more
# try after this pause; then its task goes to the other partners.
_RATE_LIMIT_RETRY_DELAY_SECONDS = 30
# A call cut off because the model service could not be reached goes on in its
# own session once the network is back, this many times per call. The first
# look comes after the first pause; a call that fails again waits longer.
_CONNECTION_RETRIES = 6
_CONNECTION_BACKOFF_SECONDS = (15, 30, 60, 120, 300, 600)
_CONNECTION_POLL_SECONDS = 10
# What a call resumed after an outage is told, ahead of its unchanged prompt.
CONNECTION_RESTORED_NOTICE = (
    "NOTICE FROM THE HOST: the connection to the model service dropped and this call ended before you finished. "
    "The connection is back and this is the same session. Go on with the same task from where you stopped: "
    "look at what your last steps actually completed before repeating any of them. "
    "The task, its rules and the reply you owe are unchanged; they follow once more for reference.\n\n")


# A call the model service itself ended with an error (not the partner's account,
# not the network) goes on in its own session after these pauses, unless another
# partner can take its task at once. At worst that is three more turns of one
# session over under two minutes per failing call; after them the failure is the
# room's to handle, whose own continue pauses from a minute up to an hour.
_PROVIDER_RETRY_SECONDS = (15, 30, 60)
_PROVIDER_RETRY_FAILURES = frozenset({"native_provider_error", "unknown_provider_error"})
PROVIDER_ERROR_NOTICE = (
    "NOTICE FROM THE HOST: the model service returned an error and this call ended before you finished. "
    "This is the same session. Go on with the same task from where you stopped: "
    "look at what your last steps actually completed before repeating any of them. "
    "The task, its rules and the reply you owe are unchanged; they follow once more for reference.\n\n")


def _provider_retry_delay(attempt):
    return _PROVIDER_RETRY_SECONDS[min(attempt, len(_PROVIDER_RETRY_SECONDS)) - 1]


def rate_limited_cleanly(result):
    """The provider refused for rate before any tool ran: the call changed nothing and can be made again."""
    observation = result.get("native_execution") if isinstance(result, dict) else None
    return (isinstance(observation, dict) and result.get("failure_code") == "provider_rate_limited"
            and result.get("cleanup_confirmed") is True and observation.get("cleanup_confirmed") is True
            and observation.get("tool_calls") == 0 and observation.get("side_effects_possible") is False)


def account_refused_cleanly(result):
    """The partner's own account turned the call away (its login or subscription
    answered 401/403) before any tool ran: nothing changed, and the same call
    gets the same answer until the user fixes that account."""
    observation = result.get("native_execution") if isinstance(result, dict) else None
    return (isinstance(observation, dict) and result.get("failure_code") == "native_provider_error"
            and (observation.get("failure_diagnostic") or {}).get("reason") == "provider_auth_error"
            and result.get("cleanup_confirmed") is True and observation.get("cleanup_confirmed") is True
            and observation.get("tool_calls") == 0 and observation.get("side_effects_possible") is False)


def _visible(text: str) -> str:
    return _SECRET.sub("[redacted]", text)


# A room whose partners all ran out of quota rechecks this often; a check
# refreshes account usage but never calls a model while still exhausted.
_QUOTA_WAIT_RECHECK_SECONDS = 300
# A result nobody could review is offered again this often (local reads only, no model call).
_REVIEWER_RECHECK_SECONDS = 20
# The host's own continue was turned away because no partner has quota (or a
# readable login) to take it. The room is then waiting for quota, whatever
# code it stopped on; it is not "about to continue".
_QUOTA_REFUSALS = frozenset({"all_partners_quota_exhausted", "agent_quota_exhausted", "agent_quota_unconfirmed"})
# A recoverable stop is continued after this pause, so cleanup receipts and
# the dedicated quota recoveries settle first.
_AUTO_CONTINUE_DELAY_SECONDS = 15
# A call record (job.json in a native call's directory) of this version lets the
# next service follow the call; one it does not know is not followed.
_CALL_RECORD_VERSION = 1
# How long a stopping service waits for a room's workers to all be in calls
# that can run on without it (one preparing its call is about to be).
_DETACH_WAIT_SECONDS = 2
# A stop that comes back with no progress is continued again, after a pause
# that grows with each repeat. The host never gives the stop up to the user:
# a failure it cannot fix at once (a provider outage, a broken tool) usually
# passes, and each attempt gives the partners another chance to work around it.
_AUTO_CONTINUE_BACKOFF_SECONDS = (60, 300, 900, 1800, 3600)
# An attempt that could not start (the continue was refused just then) is
# tried again no sooner than this.
_AUTO_CONTINUE_RETRY_SECONDS = 60
# A kept scene (a call whose outcome is unknown) is recovered by the host this
# many times since the user last spoke, each after the growing pause above;
# then the room waits for the user and says why. Each recovery is a new run:
# one read-only scene check by the partner whose call ended, then its work. At
# worst that is 3 recoveries in about 6 minutes (15 s, 60 s, 300 s), about six
# calls, per stuck scene until the user speaks, instead of one run an hour for ever.
_KEPT_SCENE_RECOVERIES = 3


# Reasons a blocked quota handoff resolves by itself once quota or a partner is back.
_HANDOFF_WAITS = frozenset({"agent_quota_exhausted", "agent_quota_unconfirmed", "all_partners_quota_exhausted",
                            "no_available_partner", "partner_receiver_busy"})
# Refusals of a specific continuation after which the last-resort restart is tried.
_GENERIC_RESTART_AFTER = frozenset({"team_cleanup_unconfirmed", "team_scope_conflict", "objective_restart_unsafe",
                                    "objective_restart_unavailable", "session_identity_unknown", "native_changes_not_imported"})


# Stops a partner's own account refusal (login, key, subscription) ends in.
_ACCOUNT_REFUSAL_STOPS = frozenset({"native_provider_error", "native_auth_unconfirmed", "api_key_rejected"})


_PROJECT_DIGESTS = {}


def _project_digest(snapshot):
    """project_digest, without encoding a large folder's whole text again on
    every read of its room.

    A folder snapshot's file content was verified against that file's SHA-256
    as it was read (FolderWorkspace._raw), so the digest of the whole snapshot
    is a function of the snapshot without the content. That smaller value is
    the key. A display read of the same state has usually computed it already
    (folder_workspace.displayed_digest); otherwise the first read of each
    state digests everything, one file at a time."""
    files = snapshot.get("files") if isinstance(snapshot, dict) else None
    if (snapshot.get("kind") if isinstance(snapshot, dict) else None) != "folder" or not isinstance(files, list) or len(files) < 64:
        return project_digest(snapshot)
    if any(not isinstance(item, dict) or not isinstance(item.get("sha256"), str) for item in files):
        return project_digest(snapshot)
    key = folder_workspace.content_free_key(snapshot)
    digest = _PROJECT_DIGESTS.get(key) or folder_workspace.displayed_digest(key)
    if digest is None:
        digest = folder_workspace.snapshot_digest(snapshot)
        if len(_PROJECT_DIGESTS) >= 16:
            _PROJECT_DIGESTS.clear()
        _PROJECT_DIGESTS[key] = digest
    return digest


def _auto_continue_delay(repeats):
    if repeats <= 0:
        return _AUTO_CONTINUE_DELAY_SECONDS
    return _AUTO_CONTINUE_BACKOFF_SECONDS[min(repeats, len(_AUTO_CONTINUE_BACKOFF_SECONDS)) - 1]
# A poll read reuses the last private-tree recovery audit behind
# can_recover_native while nothing it reads has visibly moved, for at most this
# long. recover-native, automatic or not, always audits afresh before acting.
_RECOVERY_DISPLAY_SECONDS = 30
_RECOVERY_DISPLAY_MAX_SECONDS = 300
# One action reads a room several times before it acts; an audit this recent
# is reused between those reads while every tree's stat signature still matches.
_ACTION_AUDIT_SECONDS = 60
# How long a partner the user addressed is handed work whatever its usage reads.
_USER_NAMED_SECONDS = 120
# Set while the host continues a room by itself (an automatic continue, a
# quota wait ending). What only the user's own word may do checks it.
_BY_HOST = BY_HOST
# A display read is reused only when computing it took at least this long, so a
# short room always reads afresh; then for ten times what it took, within these
# bounds, so that reading one room costs the shared loop about a tenth of its time.
_DISPLAY_REUSE_MIN_COST = 0.15
# The room list asks for every room on every poll (3 s) and shows six fields of
# each, so its rows are reused from a much lower cost: two working rooms at
# 37 ms each were more than half of what a working service's loop did (2026-12-11).
_LISTED_REUSE_MIN_COST = 0.02
_DISPLAY_REUSE_MIN_SECONDS = 10
_DISPLAY_REUSE_MAX_SECONDS = 30
# Past its expiry, while nothing it can see has moved, a display read answers
# with its last value and is computed again on a thread; for at most this long
# past the expiry, after which a read waits for it to be computed. Polled every 3 s,
# the 10 s floor otherwise recomputed every long room on the shared loop at
# every fourth poll (a 0.5-2.7 s stall every 12 s on a working service, 2026-12-14).
_DISPLAY_STALE_SECONDS = 30
# How many such refreshes, which no read waits for, compute at the same time.
# Sixteen rows of 60 ms expiring together held a cheap request up to 0.38 s
# computed one at a time, and 0.93 s all at once (2026-12-14).
_DISPLAY_REFRESHES_AT_ONCE = 1
# How long a read waits for a fresh computation when the room only moved under a
# value it kept (something was recorded there; no request acted). Past this it
# answers with that value while the computation goes on, and the read after it
# shows what that found. A long room with several partners records something
# every few seconds, and on a loaded machine each computation took 12-77 s: every
# read waited past the window's 20 s and it showed only "this read timed out"
# (2026-12-29). A read after a request acted keeps no older value and still waits.
_DISPLAY_FRESH_WAIT_SECONDS = 4
# A display read that takes at least this long appends one line saying where its
# time went to this file beside the room database, which is kept under this size.
_SLOW_READ_SECONDS = 0.5
_SLOW_READ_LOG = "slow-reads.jsonl"
_SLOW_READ_LOG_BYTES = 1 << 20


_OUTBOX_ROUTES = {"create": None, "message": "messages", "run": "runs", "suggested": "runs", "accept": "accept",
    "fork": "fork", "native_handoff": "native-handoff", "native_recovery": "recover-native",
    "objective_reassessment": "reassess-objective", "objective": "objective", "restart": "restart-objective",
    "continue": "continue", "answer": "answer", "pause": "pause", "resume": "resume", "invite": "members"}


def _outbox_body(kind, room_id, request_id, body):
    """Only original room requests belong here, never connection/auth payloads."""
    if not isinstance(kind, str) or kind not in _OUTBOX_ROUTES or not isinstance(body, dict):
        raise RoomError("invalid_request")
    checked_text(request_id, 512)
    if body.get("request_id") != request_id:
        raise RoomError("invalid_request")
    if kind == "create":
        required = {"request_id", "goal", "target"}
        optional = {"mode", "participants", "project_id", "collaboration", "work_mode", "runtime_settings", "execution_policy"}
        if room_id is not None:
            raise RoomError("invalid_request")
    else:
        checked_id(room_id)
        required, optional = {"request_id", "run_id", "revision", "digest"}, set()
        if kind == "message":
            required, optional = {"request_id", "text", "target"}, {"intent", "binding", "work_mode", "runtime_settings"}
        elif kind == "invite":
            required = {"request_id", "participants"}
        elif kind in {"run", "suggested"}:
            required |= {"text", "target", "retry"}
            optional = {"work_mode", "runtime_settings", "execution_policy"}
        elif kind == "fork":
            required |= {"text", "target"}
        elif kind in {"pause", "resume"}:
            required = {"request_id", "objective_id"}
        elif kind == "answer":
            required |= {"text", "objective_id"}
        elif kind == "native_handoff":
            required |= {"execution_policy", "runtime_settings"}
        elif kind in {"objective", "restart"}:
            required.add("execution_policy")
        elif kind == "native_recovery":
            optional = {"user_message"}
    if not required <= set(body) or set(body) - required - optional:
        raise RoomError("invalid_request")
    for field in ("goal", "text", "user_message"):
        if field in body:
            checked_message(body[field])
    if body.get("project_id") is not None:
        checked_id(body["project_id"])
    return _OUTBOX_ROUTES[kind]


def _byte_excerpt(text: str, maximum: int) -> dict:
    visible = text.encode("utf-8")[:maximum].decode("utf-8", errors="ignore")
    return {"text": visible, "truncated": visible != text,
            "omitted_characters": len(text) - len(visible)}


def _field_strings(value, keys):
    """Every string stored under one of keys anywhere in nested records, also
    inside a list or a dict of lists there (write_paths, paths by provider)."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in keys:
                for entry in (item.values() if isinstance(item, dict) else [item]):
                    if isinstance(entry, str):
                        yield entry
                    elif isinstance(entry, list):
                        yield from (name for name in entry if isinstance(name, str))
            else:
                yield from _field_strings(item, keys)
    elif isinstance(value, list):
        for item in value:
            yield from _field_strings(item, keys)


def _with_extension(paths, extension):
    """A task's paths plus the ones its extend adds, compared ignoring case like write_paths."""
    combined, held = list(paths), {path.casefold() for path in paths}
    for path in extension:
        if path.casefold() not in held:
            held.add(path.casefold())
            combined.append(path)
    return combined


class ResponseValidationError(RoomError):
    """Closed host-generated field diagnostics; never retain model values."""
    def __init__(self, code, diagnostic):
        super().__init__(code)
        self.diagnostic = diagnostic


def _command_shape_diagnostic(commands):
    """Describe validated command keys and types without copying their values."""
    def value_kind(value):
        if value is None:
            return "null"
        if isinstance(value, list):
            return "array"
        if isinstance(value, dict):
            return "object"
        if type(value) is bool:
            return "boolean"
        return "string" if isinstance(value, str) else "number"
    def field_type(value):
        return ({"type": "array", "item_types": sorted({value_kind(item) for item in value})}
                if isinstance(value, list) else value_kind(value))
    return {"command_shapes": [{"index": index, "operation": command["type"],
        "field_types": {key: field_type(command[key]) for key in sorted(command) if key != "type"}}
        for index, command in enumerate(commands)]}


def _accepts_keyword(function, name):
    """Whether a transport takes this keyword; older test transports do not."""
    try:
        parameters = inspect.signature(function).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(item.name == name or item.kind is item.VAR_KEYWORD for item in parameters)


def _names_keyword(function, name):
    """Whether a transport names this keyword itself (one taking any keyword may ignore it)."""
    try:
        return name in inspect.signature(function).parameters
    except (TypeError, ValueError):
        return False


def _native_command(candidate, index, allowed_kinds, transport_fields, nonempty_fields=frozenset()):
    """Accept canonical or flat commands without dropping non-null fields."""
    from .room_response_schema import STABLE_ONLY_FIELD
    issue = {"index": index}
    if not isinstance(candidate, dict):
        issue["expected"] = "object"
        return None, issue
    kind = candidate.get("type")
    if not isinstance(kind, str) or kind not in allowed_kinds:
        issue.update(operation="unsupported", allowed_operations=sorted(allowed_kinds))
        return None, issue
    required = _COMMAND_FIELDS[kind]
    optional = OPTIONAL_COMMAND_FIELDS.get(kind, frozenset())
    missing = sorted((required - optional - set(candidate))
                     | {key for key in nonempty_fields & required
                        if key in candidate and (not isinstance(candidate[key], str) or not candidate[key])})
    # An unwanted handoff costs nothing, so it never earns a correction call.
    unused = sorted(key for key in set(candidate) & (transport_fields - required - {STABLE_ONLY_FIELD})
                    if candidate[key] is not None)
    unknown = len(set(candidate) - transport_fields)
    if missing or unused or unknown:
        issue.update(operation=kind, missing_fields=missing, unused_fields=unused, unknown_field_count=unknown)
        return None, issue
    command = {key: candidate.get(key) for key in required}
    if kind == "complete" and "request_review" not in candidate:
        del command["request_review"]  # a schema from before the field: the result is reviewed, as it was then
    without_empty_ask(command)
    if kind in {"checkpoint", "complete", "review"} and candidate.get(STABLE_ONLY_FIELD) is not None:
        command[STABLE_ONLY_FIELD] = candidate[STABLE_ONLY_FIELD]
    return command, None


def _response(text: str, provider: str, members: tuple[str, ...] = (), *, project=False, team=False, folder=False, native=False,
              native_phase=None, can_propose=True, stable_native=False) -> dict:
    try:
        value = adapters.parse_response_object(text)
    except (ValueError, RecursionError):
        raise RoomError("invalid_agent_response") from None
    operation_key = "commands" if team else "actions"
    expected = {"message", operation_key, "state"} | ({"base_revision", "files"} if project else set())
    if folder:
        expected |= {"project_request", "edits"}
    if native:
        expected.update({"unchanged_paths", "resolved_conflicts"})
    if team and project and isinstance(value, dict) and "edits" in value:
        expected.add("edits")
    if (not isinstance(value, dict) or set(value) != expected
            or value["state"] not in ("done", "working", "needs_user")
            or not isinstance(value[operation_key], list) or not team and len(value[operation_key]) > 1):
        raise RoomError("invalid_agent_response")
    try:
        message = _visible(checked_text(value["message"]))
    except RoomError:
        raise RoomError("invalid_agent_response") from None
    action = None
    if not team and value["actions"]:
        candidate = value["actions"][0]
        if (not isinstance(candidate, dict) or set(candidate) != {"type", "to", "kind", "text"}
                or candidate["type"] != "request" or candidate["to"] not in members
                or candidate["to"] == provider or candidate["kind"] not in ("review", "help")):
            raise RoomError("invalid_agent_action")
        try:
            action = {"to": candidate["to"], "kind": candidate["kind"],
                      "text": _visible(checked_text(candidate["text"]))}
        except RoomError:
            raise RoomError("invalid_agent_action") from None
    result = {"message": message, "state": value["state"], "action": action}
    if team:
        # Native strict schemas use one closed command shape with nulls for
        # unused fields. Keep custom adapters' concise canonical commands too;
        # only the exact transport envelope may be unwrapped, never extra keys.
        nonempty_fields = frozenset()
        if native:
            from .room_response_schema import PHASE_NONEMPTY_TEXT, command_shape, stable_command_shape
            has_peers = any(member != provider for member in members)
            try:
                allowed_kinds, transport_fields = command_shape(team_phase=native_phase, can_propose=can_propose,
                    has_peers=has_peers, native=True)
            except ValueError:
                raise RoomError("invalid_team_commands") from None
            if stable_native:
                # The schema no longer carries phase rules. Allowed kinds stay
                # the job's own; only the shape of unused null fields widens.
                _, transport_fields = stable_command_shape(has_peers=has_peers)
                nonempty_fields = PHASE_NONEMPTY_TEXT.get(native_phase, nonempty_fields)
            else:
                # A per-phase schema requires these itself, except where another command kind of the
                # phase must leave the field null (a checkpoint that also allocates); that case is kept here.
                nonempty_fields = frozenset(field for field in PHASE_NONEMPTY_TEXT.get(native_phase, ())
                                            if not all(field in _COMMAND_FIELDS[kind] for kind in allowed_kinds))
        else:
            allowed_kinds, transport_fields = set(_COMMAND_FIELDS), set().union(*_COMMAND_FIELDS.values())
        commands, command_issues = [], []
        for index, candidate in enumerate(value["commands"]):
            if native:
                command, issue = _native_command(candidate, index, allowed_kinds, transport_fields, nonempty_fields)
                if issue:
                    command_issues.append(issue)
                else:
                    commands.append(command)
                continue
            # Preserve static adapters' existing full transport compatibility.
            absent = isinstance(candidate, dict) and "request_review" not in candidate
            if isinstance(candidate, dict):
                missing = transport_fields - set(candidate)
                compatible = {"cause", "repair_paths", "shares", "request_review", "options"}
                if missing and missing <= compatible and set(candidate) == transport_fields - missing:
                    candidate = {**candidate, **{key: None for key in missing}}
            if isinstance(candidate, dict) and set(candidate) == transport_fields:
                kind = candidate.get("type")
                if not isinstance(kind, str) or kind not in allowed_kinds:
                    raise RoomError("invalid_team_commands")
                required = _COMMAND_FIELDS[kind]
                if any(candidate[key] is not None for key in transport_fields - required):
                    raise RoomError("invalid_team_commands")
                # A shape from before request_review existed: the result is reviewed, as it was then.
                candidate = without_empty_ask({key: candidate[key] for key in required if not (absent and key == "request_review")})
            commands.append(candidate)
        if command_issues:
            raise ResponseValidationError("invalid_team_commands", {"commands": command_issues})
        # Semantic authority remains in the transactional task store. Redact
        # textual values before any proposal can become visible task data.
        def redact(item):
            if isinstance(item, str):
                return _visible(item)
            if isinstance(item, list):
                return [redact(entry) for entry in item]
            if isinstance(item, dict):
                return {key: redact(entry) for key, entry in item.items()}
            return item
        result["commands"] = redact(commands)
    if project:
        if (type(value["base_revision"]) is not int or value["base_revision"] < 0
                or not isinstance(value["files"], list)):
            raise RoomError("invalid_project_files")
        result.update(base_revision=value["base_revision"], files=value["files"])
        if native:
            unchanged = value["unchanged_paths"]
            if (not isinstance(unchanged, list)
                    or any(not isinstance(item, dict) or set(item) != {"path", "reason"}
                           or not isinstance(item["path"], str) or not isinstance(item["reason"], str)
                           or not item["reason"].strip() for item in unchanged)):
                raise RoomError("invalid_agent_response")
            result["unchanged_paths"] = unchanged
            resolved = value["resolved_conflicts"]
            if not isinstance(resolved, list) or any(not isinstance(path, str) for path in resolved):
                raise RoomError("invalid_agent_response")
            result["resolved_conflicts"] = resolved
        if team or folder:
            edits = value.get("edits")
            if edits is not None and not isinstance(edits, list):
                raise RoomError("invalid_project_edits")
            if edits and value["files"]:
                raise RoomError("invalid_project_edits")
            result["edits"] = edits or []
    if folder:
        request = value["project_request"]
        if request is not None:
            try:
                request = validate_request(request)
            except ValueError:
                raise RoomError("invalid_project_inspection") from None
            if value[operation_key] or result.get("files") or result.get("edits") or value["state"] != "working":
                raise RoomError("invalid_project_inspection")
        result["project_request"] = request
    return result


def _collect_in_parallel(reads):
    """Run independent reads at once: {key: read} -> {key: callable returning its result or raising its error}."""
    if not reads:
        return {}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(8, len(reads)), thread_name_prefix="private-tree-read") as pool:
        futures = {key: pool.submit(read) for key, read in reads.items()}
    return {key: future.result for key, future in futures.items()}


# What _confirm_late_cleanup and _end_cut_off_calls read from a room's events.
_LATE_CLEANUP_EVENT_KINDS = ("job_cleanup", "job_claimed", "native_process_started", "native_session_cleanup_identity")


def _sessions(snapshot):
    """Every identity with a session and a private workspace: the partners and their parallel sessions."""
    return [*snapshot["members"], *snapshot.get("parallel_sessions", ())]


def _metadata_in_batches(project, paths):
    """What metadata_for_paths over successive 16-path batches returned, read
    from one index decode. Each call re-reads and hashes the whole index, and a
    long room's poll made dozens of them."""
    if not paths:
        return []
    position = {path: offset for offset, path in enumerate(paths)}
    files = project.metadata_for_paths(list(paths))
    if len(position) != len(paths) or any(file["path"] not in position for file in files):
        return [file for offset in range(0, len(paths), 16) for file in project.metadata_for_paths(paths[offset:offset + 16])]
    return sorted(files, key=lambda file: position[file["path"]] // 16)


class _ReadTrace:
    """Where one display read spent its time: perf_counter laps summed per phase,
    and a few sizes. Times and counts only, never a file, message or token.
    notes: further fields of its log line, each made of times, counts and the
    few fixed words of _display_note. waited: how long the read waited for
    computations on other threads, while the thread that answers served
    other requests."""
    __slots__ = ("phases", "counts", "notes", "waited", "_last")

    def __init__(self):
        self.phases, self.counts, self.notes = {}, {}, {}
        self.waited = 0.0
        self._last = time.perf_counter()

    def lap(self, phase):
        """Charge the time since the previous lap to this phase."""
        now = time.perf_counter()
        self.phases[phase] = self.phases.get(phase, 0.0) + (now - self._last)
        self._last = now

    def restart(self):
        """Charge nothing before now to the next lap."""
        self._last = time.perf_counter()

    def sizes(self, snapshot):
        self.counts.update(events=len(snapshot.get("events") or ()), jobs=len(snapshot.get("jobs") or ()),
                           tasks=len((snapshot.get("team") or {}).get("tasks") or ()),
                           files=len((snapshot.get("project") or {}).get("files") or ()))


def _no_lap(_phase):
    pass


def _phases_ms(trace):
    return {phase: round(spent * 1000, 1) for phase, spent in trace.phases.items()}


def _display_note(how, flight=None, *, joined=False):
    """What one display read did, for its log line: "reused" or "stale" (its
    last value, being computed again on a thread), or computed afresh and why:
    "uncached" (never kept), "cheap" (last computed too fast to keep),
    "cleared" (a request acted since), "failed" (its refresh on a thread
    failed), "version" (something was recorded in the room), "expired" (past
    even the stale bound). "computed" is a computation this read started,
    "joined" one another read had started, whose answer it waited for. One
    on a thread adds its own time there ("thread_ms"); without it, the read
    computed on the thread that answers."""
    if how in {"reused", "stale"}:
        return {"read": how}
    note = {"read": "joined" if joined else "computed", "why": how}
    if flight is not None and flight.spent is not None:
        note["thread_ms"] = round(flight.spent * 1000, 1)
    return note


class _DisplayFlight:
    """One display read being computed on its own thread (see
    RoomService._display_read). order: when it began, among the reads that
    arrived; version, epoch and aged: the room's structural version, and how
    many display_changed and display_expired calls came before it began.
    background: a refresh no read waited for when it began; urgent: a read
    now waits for it. future: settles on the loop with its value or error.
    trace: where its time goes. spent: how long it computed on its thread."""
    __slots__ = ("order", "version", "epoch", "aged", "background", "urgent", "future", "trace", "spent")

    def __init__(self, order, version, epoch, aged, background, future, trace):
        self.order, self.version, self.epoch, self.aged = order, version, epoch, aged
        self.background, self.future, self.trace = background, future, trace
        self.urgent, self.spent = False, None


_OBJECTIVE_DECIDES_OUTCOME = frozenset({"paused", "needs_user", "checkpoint"})


def _outcome_reads_files(snapshot, active):
    """Whether collaboration_view's outcome state can depend on the project's
    files or on the objective's delivered files. The room list shows nothing
    else of either, so a list row reads them only when this holds.

    A paused, waiting or checkpointing objective sets the state by itself. A
    running one never reaches the stale-delivery question or the delivery
    check; only a finished round (ready_for_user, nothing active) reads the
    files, to tell a stale delivery. Every other room reads them."""
    status = (snapshot.get("objective") or {}).get("status")
    if status in _OBJECTIVE_DECIDES_OUTCOME:
        return False
    if status == "running":
        return (snapshot.get("team") or {}).get("phase") == "ready_for_user" and not active
    return True


def _append_bounded(path, data, limit):
    """Append one line, first dropping the older half of the file if the line
    would take it past limit. A private file: created 0600, never through a link."""
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        size = os.lstat(path).st_size
    except FileNotFoundError:
        size = 0
    if size + len(data) > limit:
        with open(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as source:
            source.seek(size // 2)
            kept = source.read()
        cut = kept.find(b"\n")
        kept = kept[cut + 1:] if cut >= 0 else b""
        temporary = path.with_name(path.name + ".tmp")
        with open(os.open(temporary, flags | os.O_TRUNC, 0o600), "wb") as output:
            output.write(kept)
        os.replace(temporary, path)
    with open(os.open(path, flags | os.O_APPEND, 0o600), "ab") as output:
        output.write(data)


class RoomService(RoomPromptMixin):
    def __init__(self, state_path: Path, workspace: Path, *, invoke=None, clock=time.time,
                 registry: AgentRegistry | None = None, runner=None, partners=None, native_invoke=None):
        if registry is not None and (invoke is not None or not isinstance(registry, AgentRegistry)):
            raise RoomError("invalid_configuration")
        self.registry = registry if registry is not None else default_registry()
        # No call has a timer of Beanest's own: a call runs until the partner
        # finishes or the user cancels it. Only a deadline the user set applies.
        self.workspace = Path(workspace).absolute()
        if not Path(workspace).is_absolute() or self.workspace.is_symlink() or self.workspace.parent.is_symlink():
            raise RoomError("invalid_workspace")
        try:
            self.workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.workspace.chmod(0o700)
        except OSError:
            raise RoomError("invalid_workspace") from None
        self.clock = clock
        self.booted_at = system_boot.booted_at
        self.partner_manager = partners
        if partners is None and registry is None and invoke is None:
            self.partner_manager = PartnerManager(self.workspace.parent.resolve() / "partners", self.registry,
                                                  clock=clock, startup_discovery=True)
        if self.partner_manager is not None:
            self.registry = self.partner_manager.registry()
            login = getattr(self.partner_manager, "native_login", None)
            if login is not None:
                # A finished login of a tool: its partners' calls may go again (see _partner_account_changed).
                ready = login.on_ready
                def logged_in(adapter):
                    if ready is not None:
                        ready(adapter)
                    self._partner_account_changed([item["id"] for item in self.registry.describe()
                                                   if item.get("adapter") == adapter])
                login.on_ready = logged_in
        self.catalog = ProjectCatalog(self.workspace.parent.resolve() / "projects")
        # The old override remains useful for existing controlled tests; explicit
        # registries always own their adapters, so two invocation sources cannot mix.
        self.invoke = invoke
        self.native_invoke = native_invoke or native_adapters.invoke_native
        self._native_names_language = _accepts_keyword(self.native_invoke, "user_language")
        # A transport that can keep its call running past this service (native_adapters.NativeCall).
        self._native_durable = _names_keyword(self.native_invoke, "durable")
        # A transport that lets the CLI read the call's context file (env and, for Claude Code, --add-dir).
        self._native_context_file = _accepts_keyword(self.native_invoke, "context_file")
        # A transport that lets the CLI read the earlier session's log (for Claude Code, --add-dir).
        self._native_earlier_log = _accepts_keyword(self.native_invoke, "earlier_session_log")
        self.native_resume = native_adapters.resume_native
        self.route_available = network_state.route_available  # replaced in tests
        self.store = RoomStore(state_path, clock=clock,
                               agents={item["id"]: item["name"] for item in self.registry.describe()},
                               agent_adapters={item["id"]: item.get("adapter", "") for item in self.registry.describe()},
                               agent_bean_styles={item["id"]: item["bean_style"] for item in self.registry.describe()})
        self.store.account_home_for = self._partner_home
        self.store.task_capabilities = self._task_capabilities
        if self.partner_manager is not None:
            self.store.account_workloads = self._account_workloads
            self.store.account_capacity = self._account_capacity
            self.store.parallel_limits = self._parallel_limits
        self.user_outbox_scope = self.store.user_outbox_scope(hashlib.sha256(str(self.workspace.resolve()).encode()).hexdigest())
        self._outbox_submissions = set()
        self._native_calls_dir = self.workspace.parent / "native-calls"
        self._native_calls = {}     # job id -> the NativeCall of its running call
        self._worker_calls = {}     # (room, member) -> the NativeCall its worker is in
        try:
            self._resumable, self._abandoned_calls, kept = self._find_resumable_calls()
            self.store.recover(keep=kept)
            self._sweep_abandoned_calls()
            # Only a call followed again still reads its context file; any other was left by a call that ended.
            job_progress.sweep_context_files(self.workspace.parent / CONTEXT_DIRECTORY,
                                             {record["job_id"] for record in self._resumable.values()})
        except BaseException:
            self.store.close()
            raise
        self._workers: dict[tuple[str, str], asyncio.Task] = {}
        # The job each worker claimed last, as (room_id, job_id); see _worker_done.
        self._held_jobs: dict[asyncio.Task, tuple[str, str]] = {}
        self._closed = False
        self._background_error = None
        self._limit_probe = None
        self._cleanup_task = None
        self.shutdown_cleanup_confirmed = None
        self._projects: dict[str, ProjectWorkspace] = {}
        self._runner_instance = runner
        self._executions: dict[str, asyncio.Task] = {}
        self._run_controls: dict[str, asyncio.Lock] = {}
        self._github_main_checks = git_status.GithubCheckCache()
        self._runtime_catalogs: dict[str, dict] = {}
        self._runtime_catalog_locks: dict[str, asyncio.Lock] = {}
        self._execution_lock = asyncio.Lock()
        # A directory capture runs off-loop so cancellation/status remain usable.
        # Cancelling a Future cannot stop a thread; explicit events and awaiting
        # the owned capture are required before confirming cleanup.
        self._captures: dict[str, tuple[asyncio.Task, threading.Event]] = {}
        self._quota_handoffs = {}
        self._quota_handoff_tasks = {}
        self._quota_waits = {}
        self._refusal_resets = {}
        self._quota_stop_audits = {}
        self._auto_continues = {}
        self._call_inboxes = {}     # job id -> the running call that can be handed something
        self._handed = set()        # what a running call was already handed, so it is handed once
        self._stop_kinds = {}
        self._recovery_displays = {}
        self._recovery_refreshing = set()   # rooms whose slow display audit is running on a thread
        self._actions = set()       # rooms one user action is now reading
        self._action_audits = {}    # room -> the records that action's tree walk was made for
        self._display_reads = {}
        self._display_dropped = {}      # (read, room) -> why its kept value went (see _display_note)
        self._display_flights = {}      # (read, room) -> the _DisplayFlight computing it on a thread now
        self._display_epoch = 0         # bumped by every display_changed: a request acted
        self._display_aged = 0          # bumped by every display_expired
        self._display_order = itertools.count()
        # Held only to test-and-set _display_reads entries.
        self._display_lock = threading.Lock()
        # A refresh no read waits for takes its turn: one at a time leaves the
        # thread that answers more of the interpreter than several together.
        # The others sleep on this until a turn frees, a read starts waiting
        # for them, or the service stops.
        self._display_turns = threading.Condition()
        self._display_refreshes = 0     # refreshes computing in their turn now
        # Held only to test-and-set what a display read on a thread and an
        # action on the loop both write: _stop_kinds, _recovery_displays,
        # _recovery_refreshing, _projects.
        self._shared_lock = threading.Lock()
        self._snapshot_order = itertools.count()
        self._stop_kind_orders = {}     # room -> which _snapshot wrote its _stop_kinds entry
        self._user_named = {}       # partner -> until when the user's own word outranks a quota block
        self._user_lifted = {}      # room -> partners whose quota hold the user's continue lifted
        self._signature_paths = {}
        self._late_cleanup_checks = {}
        self._reviewer_checks = {}   # room -> when a result nobody could review was last looked at
        self._task_leftovers = {}
        self._tree_readers = {}     # (room, provider) -> private-tree reads under way for a tidy task
        self._stranded_scans = {}   # (room, provider) -> (what the scan read, files found outside every task)
        self._departed_scans = {}   # (room, receiver, source) -> (what the scan read, files the receiver may take in)
        self._lifecycle_tasks: dict[str, asyncio.Task] = {}
        self._lifecycle_waiting: set[str] = set()
        self._lifecycle_retry_after: dict[str, float] = {}
        self._project_deletion_retry_after: dict[str, float] = {}
        self._partner_tasks: dict[str, asyncio.Task] = {}
        self._partner_retry_after: dict[str, float] = {}
        self._lifecycle_file_lock = asyncio.Lock()
        # A call's preparation and the host's own upkeep of the same private tree take turns (_hold_tree).
        self._tree_holds = set()
        self._tree_turn = threading.Condition()
        try:
            self._sync_partners()
        except BaseException:
            self.store.close()
            raise
        self._upkeep = self._start_tree_upkeep()
        # What the machine looks like to the partners' calls (machine_state); tests give their own sample.
        self._machine_sample = self._sample_machine
        self._machine_watch = machine_state.Watch(self.clock)
        self._machine_latest = None  # (monotonic time, snapshot, the running calls and PIDs it was taken with)
        self._machine_task = None
        self._call_pids = {}  # job id -> the PID its CLI runs as
        # Only a store an older version wrote has anything to move; no thread otherwise.
        self._moving = None
        if self.store.big_columns_left():
            self._moving = threading.Thread(target=self._move_big_columns, name="store-big-columns", daemon=True)
            self._moving.start()

    def _sample_machine(self, roots):
        return machine_state.sample(machine_state.call_paths(self.workspace), roots)

    def _machine_calls(self):
        """The running calls as the machine watch sees them, taken on the loop: {job id: meta} and {job id: PID}."""
        calls = dict(self._call_inboxes)
        return calls, {job_id: self._call_pids[job_id] for job_id in calls if self._call_pids.get(job_id)}

    async def _refresh_machine(self, fresh_seconds=MACHINE_FRESH_SECONDS):
        """Sample the machine off the loop unless a recent sample of the same running calls will do. Never raises."""
        calls, roots = self._machine_calls()
        running = (frozenset(calls), tuple(sorted(roots.items())))
        latest = self._machine_latest
        if latest is not None and time.monotonic() - latest[0] < fresh_seconds and latest[2] == running:
            return latest[1]
        try:
            snapshot = await asyncio.to_thread(self._machine_sample, roots)
        except Exception:
            return None
        self._machine_latest = (time.monotonic(), snapshot, running)
        return snapshot

    def _machine_context(self, job):
        """context.machine for this call's prompt, from the latest sample; None when there is none."""
        latest = self._machine_latest
        if latest is None or time.monotonic() - latest[0] > 2 * MACHINE_FRESH_SECONDS:
            return None
        try:
            return machine_state.start_view(latest[1], dict(self._call_inboxes), job.get("room_id"), exclude=job.get("id"))
        except Exception:
            return None

    def _note_call_process(self, job, pid):
        self.store.record_native_process(job["id"], pid)
        if type(pid) is int and pid > 1:
            self._call_pids[job["id"]] = pid

    def _watch_machine_while_calls_run(self):
        if (self._machine_task is None or self._machine_task.done()) and not self._closed:
            self._machine_task = asyncio.create_task(self._watch_machine())

    async def _watch_machine(self):
        """While any call runs: look at the machine every MACHINE_POLL_SECONDS and tell the calls what got tight."""
        while not self._closed and self._call_inboxes:
            await asyncio.sleep(MACHINE_POLL_SECONDS)
            try:
                await self._tell_calls_about_machine()
            except Exception:
                pass  # Only advice is at stake; the next look goes on.

    async def _tell_calls_about_machine(self):
        snapshot = await self._refresh_machine(fresh_seconds=0)
        if snapshot is None:
            return []
        calls, _roots = self._machine_calls()
        levels = self._machine_watch.levels(snapshot)
        earlier = self._machine_watch.earlier_free()
        told = []
        for job_id, kinds in self._machine_watch.due(levels, calls).items():
            call = calls[job_id]
            heading, text = machine_state.notice(snapshot, kinds, levels, job_id, calls, call["room"], earlier)
            if job_progress.append_inbox(call["path"], heading, text):
                self._machine_watch.told(job_id, kinds, levels)
                self.store.record_call_inbox(job_id, "machine_state", "system", task_id=call["task_id"])
                told.append(job_id)
        return told

    def _move_big_columns(self):
        """Move what an older version stored in the big rows aside (RoomStore.move_big_columns_aside). Off the loop."""
        try:
            while not self._closed and self.store.move_big_columns_aside():
                time.sleep(0.05)
        except Exception:
            pass  # Only speed is at stake; the next start goes on.

    def _sync_partners(self):
        if self.partner_manager is not None:
            self.registry = self.partner_manager.registry()
            enabled = set(self.partner_manager.available_ids())
            self.store.agents = {spec["id"]: spec["name"] for spec in self.registry.describe() if spec["id"] in enabled}
            self.store.agent_adapters = {spec["id"]: spec.get("adapter", "") for spec in self.registry.describe()}
            self.store.agent_bean_styles = {spec["id"]: spec["bean_style"] for spec in self.registry.describe()}

    async def list_projects(self):
        self._available()
        return {"projects": self.catalog.list()}

    async def read_code_status(self, room_id, *, workspace=None, refresh_remote=False):
        """Inspect a registration, native cwd, or exact delivery's repository."""
        self._available()
        deadline = time.monotonic() + git_status.CODE_STATUS_SECONDS
        context = self._code_status_context(room_id, metadata_only=True)
        snapshot, workspaces = context["snapshot"], context["workspaces"]
        native_states, retained_states = context["native_states"], context["retained_states"]
        canonical, canonical_changes = context["canonical"], context["canonical_changes"]
        deliveries, _ = await asyncio.to_thread(self._code_delivery_workspaces, room_id, snapshot,
            [Path(item["path"]) for item in workspaces], deadline=deadline)
        workspaces.extend(deliveries)
        delivery_repository = await asyncio.to_thread(self._delivery_repository, room_id, workspaces, deadline=deadline)
        if not workspaces:
            return {**git_status.empty_status("no_project_workspace", now=self.clock),
                    "state": "unbound", "workspace_id": None, "workspaces": [], "delivery_repository": delivery_repository}
        requested = workspace or (delivery_repository["workspace_id"] if delivery_repository["state"] == "bound" else None)
        selected = next((item for item in workspaces if item["id"] == requested), None) if requested else workspaces[0]
        if selected is None:
            raise RoomError("invalid_code_workspace")
        # Report links are evidence, not additional publication obligations.
        # Inspect their working tree only when the user selects its details.
        target_id = delivery_repository["workspace_id"] if delivery_repository["state"] == "bound" else None
        inspected = [item for item in workspaces if item["id"] in {selected["id"], target_id}
                     or item["kind"] == "project"]
        results = await asyncio.gather(*(asyncio.to_thread(git_status.read_status, item["path"],
            now=self.clock, deadline=deadline) for item in inspected))
        statuses = {item["id"]: result for item, result in zip(inspected, results)}
        result = statuses[selected["id"]]
        summary = await asyncio.to_thread(code_delivery.summarize, workspaces, statuses=statuses,
            native_states=native_states, canonical=canonical, canonical_changes=canonical_changes,
            retained_states=retained_states, refresh_remote=refresh_remote, now=self.clock, deadline=deadline,
            delivery_repository=delivery_repository, remote_cache=self._github_main_checks)
        return {**result, "workspace_id": selected["id"], "workspaces": workspaces, "delivery_summary": summary,
                "delivery_repository": delivery_repository}

    def _source_repository(self, room_id, project_id):
        """The real Git repository this room delivers to, if the host knows it."""
        deadline = time.monotonic() + 5
        binding = self.store.delivery_repository(room_id)
        if binding is None:
            project = next((item for item in self.catalog.list() if item["id"] == project_id), None)
            if project is not None and project.get("path"):
                try:
                    return git_status.repository_identity(project["path"], deadline=deadline)["root"]
                except git_status._GitError:
                    pass
            binding = self.store.inherited_delivery_repository(room_id)
            if binding is None:
                return None
        identity = git_status.repository_identity(binding["path"], deadline=deadline)
        return identity["root"] if git_status.same_repository(identity, binding["identity"]) else None

    def _external_source_changes(self, job, snapshot):
        """Commits that reached the delivery repository while this room was idle.

        Work done outside the room (the user, another agent or room) otherwise
        stays invisible: partners resume a stale board and redo or review
        superseded work. Commits made while one of this room's jobs was running
        are attributed to the room. Observation never blocks a job.
        """
        room_id = job["room_id"]
        run_id = job["team"]["run_id"]
        recorded = [{key: event.get(key) for key in ("seq", "repository", "from_head", "to_head", "commits",
                                                     "external_count", "complete", "observed_at")}
                    for event in snapshot["events"]
                    if event["kind"] == "source_advanced_externally" and event.get("run_id") == run_id][-3:]
        try:
            root = self._source_repository(room_id, snapshot["room"].get("project_id"))
            if root is None:
                return recorded
            previous = self.store.source_observation(room_id)
            since = previous["head"] if previous and previous.get("root") == root else None
            if since is None:
                # First observation of an existing room: start from the HEAD
                # as of its last completed job, so work done while it sat
                # stopped is not silently taken as the starting point. Failed
                # or cancelled calls since then did not advance the board.
                idle_since = max((event["created_at"] for event in snapshot["events"]
                                  if event["kind"] == "job_finished" and event.get("status") == "completed"
                                  and event.get("job_id") != job["id"]), default=None)
                if idle_since is not None:
                    since = git_status.commit_at(root, idle_since, deadline=time.monotonic() + 5)
            observed = git_status.head_commits(root, since, limit=30, deadline=time.monotonic() + 5)
        except (git_status._GitError, ProjectCatalogError, OSError, ValueError, KeyError, TypeError):
            return recorded
        now = self.clock()
        observation = {"root": root, "head": observed["head"], "observed_at": now}
        if since is None or since == observed["head"]:
            if previous is None or previous.get("head") != observed["head"] or previous.get("root") != root:
                self.store.advance_source_observation(room_id, previous, observation)
            return recorded
        # A job's window runs from its claim to its last recorded event (an
        # interrupted job ends with job_cleanup, not job_finished); only jobs
        # still queued or working stay open until now.
        claimed, last_seen = {}, {}
        for event in snapshot["events"]:
            identifier = event.get("job_id")
            if not identifier:
                continue
            if event["kind"] == "job_claimed":
                claimed.setdefault(identifier, event["created_at"])
            last_seen[identifier] = max(last_seen.get(identifier, 0), event["created_at"])
        active = {item["id"] for item in snapshot["jobs"] if item.get("status") in {"queued", "working"}}
        windows = [(start - 5, (now if job_id in active else last_seen[job_id]) + 5)
                   for job_id, start in claimed.items()]
        outside = [commit for commit in observed["commits"]
                   if not any(start <= commit["committed_at"] <= end for start, end in windows)]
        if observed["complete"] and not outside:
            self.store.advance_source_observation(room_id, previous, observation)
            return recorded
        change = {"repository": Path(root).name, "from_head": since, "to_head": observed["head"],
                  "commits": [{"sha": commit["sha"], "committed_at": commit["committed_at"],
                               "subject": _visible(commit["subject"])} for commit in outside],
                  "external_count": len(outside), "complete": observed["complete"], "observed_at": now,
                  "run_id": run_id, "job_id": job["id"]}
        if self.store.advance_source_observation(room_id, previous, observation, change):
            recorded.append({key: change[key] for key in ("repository", "from_head", "to_head", "commits",
                                                         "external_count", "complete", "observed_at")})
        return recorded[-3:]

    def _code_status_context(self, room_id, *, metadata_only=False):
        snapshot = self.store.snapshot(room_id)
        workspaces = []
        native_states = []
        retained_states = []
        canonical = None
        canonical_changes = None
        if snapshot["room"]["mode"] in PROJECT_MODES:
            try:
                project = self._project(room_id)
                read = project.metadata_snapshot if metadata_only and isinstance(project, FolderWorkspace) else project.snapshot
                project_snapshot = read()
                canonical = {entry["path"]: entry["sha256"] for entry in project_snapshot["files"]}
                baseline_snapshot = read(1) if project_snapshot["revision"] else project_snapshot
                baseline = {entry["path"]: entry for entry in baseline_snapshot["files"]}
                current = {entry["path"]: entry for entry in project_snapshot["files"]}
                canonical_changes = {path: current.get(path) for path in set(baseline) | set(current)
                    if (baseline.get(path, {}).get("sha256"), baseline.get(path, {}).get("executable"))
                        != (current.get(path, {}).get("sha256"), current.get(path, {}).get("executable"))}
                # A captured file a partner deleted is wanted absent from the delivery.
                canonical_changes.update({file["path"]: None for file in project_snapshot.get("deleted_files", [])})
                source = project_snapshot.get("source") or {}
            except ProjectWorkspaceError:
                source = {}
            if not source.get("path"):
                source = next((project for project in self.catalog.list()
                    if project["id"] == snapshot["room"]["project_id"]), {})
            if source.get("path"):
                workspaces.append({"id": "project", "kind": "project",
                    "label": "登记目录 · " + Path(source["path"]).name,
                    "label_i18n": {"parts": [{"key": "登记目录 · {p0}", "params": {"p0": Path(source["path"]).name}}]},
                    "path": source["path"]})
        for member in _sessions(snapshot):
            state = self.store.native_workspace(room_id, member["id"])
            if state:
                native_states.append(state)
                workspaces.append({"id": "native:" + member["id"], "kind": "native",
                    "label": member["name"] + "工作副本",
                    "label_i18n": {"parts": [{"key": "{p0}工作副本", "params": {"p0": member["name"]}}]},
                    "provider": member["id"], "path": state["project"]})
            retained = self.store.directed_retained_work(room_id, member["id"])
            if retained and retained["observation"]["files"]:
                retained_states.append(retained)
        for retained in self.store.pending_retained_work(room_id):
            state = self.store.native_workspace(room_id, retained["provider"])
            retained_states.append({**retained, "source_project": state["project"] if state else None})
        return {"snapshot": snapshot, "workspaces": workspaces, "native_states": native_states,
                "retained_states": retained_states, "canonical": canonical, "canonical_changes": canonical_changes}

    def _delivery_repository(self, room_id, workspaces, *, deadline):
        binding = self.store.delivery_repository(room_id)
        candidates = [item for item in workspaces if item["kind"] == "delivery"]
        project = next((item for item in workspaces if item["kind"] == "project"), None)
        project_identity = None
        if project is not None:
            try:
                project_identity = git_status.repository_identity(project["path"], deadline=deadline)
                candidates.insert(0, project)
            except git_status._GitError:
                pass
        source = "user"
        if binding is None and project_identity is None:
            # A new room of the same registered project keeps delivering to
            # the repository the user chose before; choosing again overrides.
            binding = self.store.inherited_delivery_repository(room_id)
            source = "project_history"
        if binding is not None:
            target = next((item for item in workspaces if item["id"] == binding["workspace_id"]), None)
            if target is None:
                # The user's directory grant survives a later missing report link.
                target = {"id": binding["workspace_id"], "path": binding["path"],
                          "label": binding["label"], "kind": "delivery"}
                workspaces.append(target)
                candidates.append(target)
            try:
                identity = git_status.repository_identity(target["path"], deadline=deadline)
                valid = git_status.same_repository(identity, binding["identity"])
                failure_reason = "delivery_repository_changed"
            except git_status._GitError:
                valid = False
                failure_reason = "delivery_repository_unavailable"
            state, reason, target_id = ("bound" if valid else "unknown",
                None if valid else failure_reason, target["id"])
        elif project_identity is not None:
            state, reason, target_id, source = "bound", None, project["id"], "registered_project"
        else:
            state, reason, target_id, source = "unbound", "delivery_repository_unbound", None, None
        return {"state": state, "reason": reason, "workspace_id": target_id, "source": source,
                "candidates": [{"workspace_id": item["id"], "label": item["label"],
                                **({"label_i18n": item["label_i18n"]} if "label_i18n" in item else {})}
                               for item in candidates]}

    async def bind_delivery_repository(self, room_id, *, workspace_id):
        """A user selects a discovered repository; reports cannot bind one."""
        self._available()
        if not isinstance(workspace_id, str) or not workspace_id or len(workspace_id) > 100:
            raise RoomError("invalid_delivery_repository")
        deadline = time.monotonic() + git_status.CODE_STATUS_SECONDS
        context = self._code_status_context(room_id)
        workspaces = context["workspaces"]
        deliveries, _ = await asyncio.to_thread(self._code_delivery_workspaces, room_id, context["snapshot"],
            [Path(item["path"]) for item in workspaces], deadline=deadline)
        workspaces.extend(deliveries)
        target = next((item for item in workspaces if item["id"] == workspace_id and item["kind"] != "native"), None)
        if target is None:
            raise RoomError("invalid_delivery_repository")
        try:
            identity = await asyncio.to_thread(git_status.repository_identity, target["path"], deadline=deadline)
        except git_status._GitError:
            raise RoomError("delivery_repository_unavailable") from None
        self.store.bind_delivery_repository(room_id, {"workspace_id": target["id"], "path": target["path"],
            "label": target["label"], "identity": identity})
        return {"delivery_repository": await asyncio.to_thread(self._delivery_repository,
            room_id, workspaces, deadline=deadline)}

    def _code_delivery_workspaces(self, room_id, snapshot, known_roots, *, deadline=None):
        """Use the latest accepted references and explicit file registrations.

        Captured copies already have their own selectors. Their ancestors must
        not turn an ignored private copy into the coordinator's repository.
        """
        # Repository discovery consumes delivered task reports, not document
        # previews (which are marked non-external and discarded below).
        sources = self._room_media_sources(room_id, snapshot=snapshot, include_documents=False)
        external = sorted(((text, source) for text, source, allowed in sources[1] if allowed),
            key=lambda item: item[1].get("delivery", {}).get("seq", -1), reverse=True)
        workspaces, inspected, files = {}, {}, {}

        def register(asset):
            path = Path(asset["_path"])
            if not asset["available"] or any(path.is_relative_to(root) for root in known_roots):
                return None
            # Several references to one delivered file need only one Git lookup.
            if path not in inspected:
                inspected[path] = git_status.repository_for_file(path, deadline=deadline)
            root = inspected[path]
            if root is None:
                return None
            identifier = "delivery:" + hashlib.sha256(str(root).encode("utf-8")).hexdigest()
            workspaces.setdefault(identifier, {"id": identifier, "kind": "delivery",
                "label": "交付所在仓库 · " + root.name,
                "label_i18n": {"parts": [{"key": "交付所在仓库 · {p0}", "params": {"p0": root.name}}]},
                "path": str(root),
                "source": {"asset_id": asset["id"], **asset["source"]}})
            return identifier

        for asset in self._room_media_assets(room_id, sources=(snapshot, [], sources[2])):
            if asset["available"]:
                files[Path(asset["_path"])] = asset
            register(asset)
        batches = {}
        for text, source in external:
            source_run = source.get("delivery", {}).get("run_id") or source.get("run_id")
            batches.setdefault(source_run, []).append((text, source))
        for batch in batches.values():
            preferred = set()
            for text, source in batch:
                for reference in room_media.local_references(text):
                    try:
                        path = self._media_reference_path(reference)
                        if not path.is_absolute() or any(path.is_relative_to(root) for root in known_roots):
                            continue
                        if path not in files:
                            files[path] = self._media_asset(room_id, path, reference, source)
                        identifier = register({**files[path], "source": source})
                    except (RoomError, room_media.MediaError):
                        continue
                    if identifier:
                        preferred.add(identifier)
            if preferred:
                return list(workspaces.values()), sorted(preferred)
        # A precise older registration remains useful when newer deliveries are
        # only private documents. Multiple repositories still require selection.
        return list(workspaces.values()), sorted(workspaces)

    def _checked_runtime_settings(self, value, members, work_mode, *, eligible_members=None):
        if value is None:
            return None
        try:
            settings = normalized_settings(value, members, work_mode)
            choices = settings if eligible_members is None else {
                **settings, "members": {identifier: choice for identifier, choice in settings["members"].items()
                                        if identifier in eligible_members}}
            validate_choices(choices, {identifier: self.registry.get(identifier) for identifier in members},
                             self._member_catalogs(members))
            return settings
        except RuntimeSettingsError as error:
            raise RoomError(error.code) from None

    def _checked_runtime_change(self, snapshot, *, work_mode=None, runtime_settings=None):
        try:
            change = configuration_update(snapshot["runtime_configuration"]["desired"],
                [member["id"] for member in snapshot["members"]], work_mode=work_mode, runtime_settings=runtime_settings)
            if change is not None:
                if not snapshot["runtime_configuration"]["can_edit"]:
                    raise RoomError(snapshot["runtime_configuration"]["reason"])
                settings = change["runtime_settings"]
                if settings and settings["permission"] == "full_access" and snapshot["room"]["mode"] != "native_project":
                    raise RoomError("native_permission_required")
                if runtime_settings is not None:
                    self._checked_runtime_settings(settings, [member["id"] for member in snapshot["members"]], change["work_mode"],
                                                   eligible_members=self.store.dispatchable_member_ids(snapshot["room"]["id"]))
            return change
        except RuntimeSettingsError as error:
            raise RoomError(error.code) from None

    async def runtime_options(self):
        """Memory only. Merely rendering a form must never launch a CLI."""
        self._available()
        partners = {}
        scopes = self.partner_manager.account_scopes() if self.partner_manager is not None else {}
        for spec in self.registry.describe():
            registered = self.registry.get(spec["id"])
            supported = registered.supports_runtime_settings and spec["adapter"] in NATIVE_IDS
            partners[spec["id"]] = {"state": "not_checked" if supported else "unavailable",
                "supported": supported, "models": [], "checked_at": None,
                "reason": None if supported else "runtime_settings_unsupported",
                **(self._runtime_catalogs.get(scopes.get(spec["id"], spec["adapter"]), {}) if supported else {}),
                **(self._api_catalog(spec["id"]) or {})}
        return {"permissions": [dict(item) for item in PERMISSIONS], "partners": partners,
                "scope": "coordinator_owned_only"}

    def _api_catalog(self, partner_id):
        """An API model partner's saved model list; its endpoint is never asked."""
        if self.partner_manager is None:
            return None
        try:
            return self.partner_manager.api_runtime_options(partner_id)
        except PartnerError:
            return None

    def _member_catalogs(self, members):
        """Catalogs to check model choices against: a partner's own list first, then its tool's."""
        catalogs = dict(self._runtime_catalogs)
        for identifier in members:
            catalog = self._api_catalog(identifier)
            if catalog is not None:
                catalogs[identifier] = catalog
        return catalogs

    async def refresh_runtime_options(self, partner_id):
        self._available()
        spec = self.registry.get(partner_id)
        if spec is None:
            raise RoomError("unknown_partner")
        if not spec.supports_runtime_settings or spec.adapter not in NATIVE_IDS:
            raise RoomError("runtime_settings_unsupported")
        if self._api_catalog(partner_id) is not None:
            return await self.runtime_options()
        scope = self.partner_manager.account_scope(partner_id) if self.partner_manager is not None else spec.adapter
        async with self._runtime_catalog_locks.setdefault(scope, asyncio.Lock()):
            cached = self._runtime_catalogs.get(scope)
            if cached is None or self.clock() - cached["checked_at"] >= 55:
                try:
                    with adapters.account_home(spec.adapter, self._partner_home(partner_id)):
                        metadata = await adapters.runtime_options(spec.adapter, self.workspace)
                    self._runtime_catalogs[scope] = {**metadata, "state": "ready", "checked_at": self.clock()}
                except (adapters.AccountTelemetryError, OSError, RuntimeError, asyncio.TimeoutError):
                    self._runtime_catalogs[scope] = {"state": "unavailable", "models": [],
                        "checked_at": self.clock(), "reason": "runtime_options_unavailable"}
        return await self.runtime_options()

    async def register_project(self, name, path, files=None, *, selection_kind="files"):
        self._available()
        if selection_kind not in {"folder", "files"} or selection_kind == "folder" and files is not None:
            raise RoomError("invalid_project_request")
        project = (self.catalog.register_folder(name, path) if selection_kind == "folder"
                   else self.catalog.register(name, path, files))
        return {"project": project, "projects": self.catalog.list()}

    async def set_project_lifecycle(self, project_id, action, request_id=None):
        self._available()
        checked_lifecycle_action(action)
        if request_id is not None:
            if action != "remove":
                raise RoomError("invalid_lifecycle_action")
            self.store.request_project_deletion(project_id, request_id)
            self._resume_project_deletions()
            return self._project_deletion_response(self.store.project_deletion(request_id))
        if self.store.project_deletion_pending(project_id):
            raise RoomError("project_deletion_pending")
        project = self.catalog.set_lifecycle(project_id, action)
        return {"project": project, "projects": self.catalog.list()}

    async def rename_project(self, project_id, name):
        """Rename a registration. Rooms keep their own copies and recorded source."""
        self._available()
        if self.store.project_deletion_pending(project_id):
            raise RoomError("project_deletion_pending")
        project = self.catalog.rename(project_id, name)
        return {"project": project, "projects": self.catalog.list()}

    def _resume_project_deletions(self):
        for operation in self.store.pending_project_deletions():
            key = operation["request_key"]
            if time.monotonic() < self._project_deletion_retry_after.get(key, 0):
                continue
            try:
                self.catalog.remove_registration(operation["project_id"])
            except (ProjectCatalogError, OSError) as error:
                self.store.finish_project_deletion(key, error=getattr(error, "code", "project_catalog_unavailable"))
                self._project_deletion_retry_after[key] = time.monotonic() + 1
            else:
                self.store.finish_project_deletion(key)

    def _project_deletion_response(self, operation):
        done = operation["status"] == "completed"
        result = {"project_id": operation["project_id"], "deleted": done,
                  "projects": self.catalog.list(), "project_deletion": operation}
        if done:
            result["project"] = {"id": operation["project_id"], "deleted": True}
        return result

    async def read_project_deletion(self, request_id):
        self._available()
        return self._project_deletion_response(self.store.project_deletion(request_id))

    def _schedule_limit_probe(self):
        if (self.partner_manager is not None and (self._limit_probe is None or self._limit_probe.done())
                and self.partner_manager.limit_probe_targets()):
            self._limit_probe = asyncio.create_task(self.partner_manager.probe_unknown_limits())

    async def list_partners(self):
        self._available()
        self._schedule_limit_probe()
        profiles = self.partner_manager.profiles() if self.partner_manager is not None else [
            {**spec, "enabled": True, "builtin": True, "lifecycle_state": "active",
             "installation": {"state": "unknown"},
             "health": {"state": "unknown", "checked_at": None, "version": None,
                        "cli_available": None, "auth": {"method": None, "subscription_confirmed": None}}}
            for spec in self.registry.describe()]
        from .partner_manager import connection_templates, connection_protocol
        from .api_models import presets as api_model_presets
        return {"partners": [{**item, "monitor": self.store.monitor(item["id"])} for item in profiles],
                "api_model_presets": api_model_presets() if self.partner_manager is not None else [],
                "partner_lifecycle_operations": [self._public_partner_operation(operation) for operation in self.store.partner_operations()],
                "connection_templates": connection_templates() if self.partner_manager is not None else [],
                "connection_protocol": connection_protocol() if self.partner_manager is not None else None,
                "discovery": (self.partner_manager.discovery() if self.partner_manager is not None
                              else unavailable_discovery()),
                "bean_styles": bean_styles(),
                "supported_adapters": (self.partner_manager.supported_adapters() if self.partner_manager is not None else []),
                "observed_at": self.clock(), "scope": "coordinator_owned_only"}

    async def refresh_availability(self):
        self._available()
        if self.partner_manager is not None:
            await self.partner_manager.refresh_availability()
        return await self.list_partners()

    async def request_availability_recheck(self, partner_id):
        self._available()
        if self.partner_manager is None:
            raise RoomError("partner_management_unavailable")
        event = self.partner_manager.request_availability_recheck(partner_id)
        return {**(await self.list_partners()), "availability_event": event}

    async def _guard_availability(self, members):
        if self.partner_manager is None:
            return
        if (not isinstance(members, (list, tuple)) or any(not safe_agent_id(identifier) for identifier in members)
                or len(set(members)) != len(members)
                or any(self.registry.get(identifier) is None for identifier in members)):
            return  # The ordinary store validator supplies the original error.
        if self.invoke is None:
            await self.partner_manager.refresh_availability(members)
        for identifier in members:
            availability = self.partner_manager.get(identifier)["availability"]
            if self._user_named_now(identifier, availability):
                continue
            if availability["state"] == "blocked":
                raise RoomError("agent_quota_unconfirmed" if availability["reason"] == "account_identity_unknown"
                                else "agent_quota_exhausted")

    def _user_named_now(self, identifier, availability):
        """The user addressed this partner: its own call answers, not this
        host. A spending cap is the user's own earlier word about their
        money, so naming the partner does not spend past it."""
        return (self._user_named.get(partner_of(identifier), 0) > time.monotonic()
                and availability["reason"] not in {"spend_cap_reached", "api_spend_state_corrupt"})

    def _held_by_reading(self, identifier):
        """Whether what this host reads of a partner's quota or login keeps work from it."""
        if self.partner_manager is None:
            return False
        availability = self.partner_manager.get(identifier)["availability"]
        if self._user_named_now(identifier, availability):
            return False
        return availability["state"] == "blocked" or availability.get("selectable") is False

    async def add_partner(self, **profile):
        self._available()
        if self.partner_manager is None:
            raise RoomError("partner_management_unavailable")
        self.partner_manager.add(**profile)
        self._sync_partners()
        return await self.list_partners()

    async def set_partner_enabled(self, partner_id, enabled, request_id=None):
        self._available()
        if self.partner_manager is None:
            raise RoomError("partner_management_unavailable")
        if type(enabled) is not bool:
            raise RoomError("invalid_partner_enabled")
        response = await self._request_partner_operation(partner_id, "enable" if enabled else "disable", request_id)
        if enabled:
            self._partner_account_changed([partner_id])
        return response

    async def set_partner_lifecycle(self, partner_id, action, request_id=None):
        self._available()
        checked_lifecycle_action(action)
        if self.partner_manager is None:
            raise RoomError("partner_management_unavailable")
        response = await self._request_partner_operation(partner_id, "soft_remove" if action == "remove" and request_id is None else action, request_id)
        if action == "restore":
            self._partner_account_changed([partner_id])
        return response

    @staticmethod
    def _public_partner_operation(operation):
        return {key: operation[key] for key in ("id", "request_id", "provider", "action", "status", "stage", "error", "created_at", "updated_at")} | {
            "targets": [{key: target.get(key) for key in ("room_id", "state", "reason")} for target in operation["targets"]]}

    async def _partner_response(self, operation):
        return {**(await self.list_partners()), "partner_lifecycle_operation": self._public_partner_operation(operation),
                "deleted": operation["action"] == "remove" and operation["status"] == "completed"}

    async def read_partner_operation(self, request_id):
        self._available()
        return await self._partner_response(self.store.partner_operation(request_id))

    async def _request_partner_operation(self, provider, action, request_id):
        request_id = str(uuid4()) if request_id is None else request_id
        try:
            prior = self.store.partner_operation(request_id)
        except RoomError as error:
            if error.code != "partner_lifecycle_operation_not_found":
                raise
            profile = self.partner_manager.get(provider)
            adapter = profile["adapter"]
            if action in {"enable", "disable"} and profile["lifecycle_state"] != "active":
                raise RoomError("partner_inactive")
        else:
            adapter = prior["adapter"]
        operation = self.store.request_partner_operation(provider, adapter, action, request_id)
        self._resume_partner_operations()
        # Configuration-only operations finish immediately without a separate
        # user step. Owned workers still use the persistent background intent.
        task = self._partner_tasks.get(operation["id"])
        if task:
            await asyncio.wait({task}, timeout=0.05)
        return await self._partner_response(self.store.partner_operation(request_id))

    def _resume_partner_operations(self):
        if self._closed or self.partner_manager is None:
            return
        for operation in self.store.partner_operations():
            identifier = operation["id"]
            needed = operation["status"] == "pending" or any(target["state"] in {"retained", "waiting_receiver", "inspecting", "inspected"} for target in operation["targets"])
            if (not needed or time.monotonic() < self._partner_retry_after.get(identifier, 0)
                    or identifier in self._partner_tasks and not self._partner_tasks[identifier].done()):
                continue
            task = asyncio.create_task(self._perform_partner_operation(operation))
            self._partner_tasks[identifier] = task
            task.add_done_callback(self._worker_done)

    async def _perform_partner_operation(self, operation):
        identifier, provider = operation["id"], operation["provider"]
        try:
            if operation["status"] == "pending":
                # A cleanup failure in one room must not leave this profile's
                # other owned calls running. Send every cancellation before
                # waiting or inspecting any individual room's receipts.
                workers = {worker for target in operation["targets"] if target["state"] == "pending"
                           if (worker := self._workers.get((target["room_id"], provider))) is not None and not worker.done()}
                for worker in workers:
                    worker.cancel()
                if workers:
                    _, pending = await asyncio.wait(workers, timeout=14)
                    if pending:
                        raise RoomError("partner_cleanup_unconfirmed")
                for target in operation["targets"]:
                    if target["state"] != "pending":
                        continue
                    reason = self.store.partner_target_cleanup_reason(target)
                    if reason:
                        raise RoomError(reason)
                    self.store.set_partner_stage(identifier, "retaining")
                    target = await self._lifecycle_thread(self._retain_partner_target, operation, target)
                    self.store.update_partner_target(identifier, target)
                self.store.set_partner_stage(identifier, "configuration")
                if operation["action"] in {"enable", "disable"}:
                    self.partner_manager.set_enabled(provider, operation["action"] == "enable")
                elif operation["action"] == "remove":
                    self.partner_manager.remove_profile(provider)
                else:
                    self.partner_manager.set_lifecycle(provider, "remove" if operation["action"] == "soft_remove" else operation["action"])
                self._sync_partners()
                self.store.finish_partner_operation(identifier)
            operation = self.store.partner_operation(operation["request_id"])
            for target in operation["targets"]:
                if target["state"] not in {"done", "superseded"}:
                    try:
                        await self._continue_partner_handoff(operation, target)
                    except (RoomError, ProjectWorkspaceError, native_workspace.NativeWorkspaceError, OSError) as error:
                        target.update(reason=getattr(error, "code", "partner_handoff_binding_changed"), state="blocked")
                        self.store.update_partner_target(identifier, target)
        except (RoomError, PartnerError, ProjectWorkspaceError, native_workspace.NativeWorkspaceError, OSError) as error:
            if self.store.partner_operation(operation["request_id"])["status"] == "pending":
                self.store.finish_partner_operation(identifier, error=getattr(error, "code", "partner_configuration_unavailable"))
        finally:
            self._partner_retry_after[identifier] = time.monotonic() + 1

    def _retain_partner_target(self, operation, target):
        """Freeze current authorized private bytes without importing them."""
        try:
            snapshot = self.store.snapshot(target["room_id"])
        except RoomError as error:
            if error.code != "room_not_found":
                raise
            return {**target, "state": "done", "reason": "room_deleted"}
        paths = sorted({path for task in target["tasks"] for path in json.loads(task["write_paths_json"])})
        retained = {**target, "state": "retained" if target["run_id"] else "done", "reason": None,
                    "paths": paths, "retained_files": [], "observation": {"files": []}, "source_state": None}
        if snapshot["room"]["mode"] != "native_project":
            return retained
        state = self.store.native_workspace(target["room_id"], operation["provider"])
        if state is not None:
            retained["source_state"] = {key: state[key] for key in ("project", "revision", "index_sha256")}
            try:
                archive = state.get("partial_archive")
                allowed = sorted(set(paths) | set(archive["paths"] if archive else []))
                changes = native_workspace.collect_changes(state["project"], state, allowed, resolved_conflicts=[])
                if changes["blocked"]:
                    retained["audit_blocked"] = changes["blocked"]
                    raise RoomError("native_changes_not_imported")
                if archive and self._native_metadata_observation(state, changes, archive["paths"], [])["files"] != archive["observation"]["files"]:
                    raise RoomError("native_recovery_unpublished_changes")
                retained.update(observation=self._native_metadata_observation(state, changes, paths, []),
                    retained_files=[{key: file[key] for key in ("path", "previous_sha256", "sha256", "bytes")}
                                    for file in changes["files"] if file["path"] in paths])
            except (RoomError, native_workspace.NativeWorkspaceError, OSError) as error:
                # Removing configuration never removes this tree. An unsafe
                # handoff stays blocked, independently of the user's removal.
                retained.update(state="blocked", reason=getattr(error, "code", "native_recovery_unpublished_changes"))
                return retained
        project = self._project(target["room_id"])
        canonical, digest = project_state(project)
        retained["binding"] = {"revision": canonical["revision"], "digest": digest,
                               "files": [{key: file.get(key) for key in ("path", "sha256", "owner")}
                                         for file in self._partner_path_metadata(project, paths)]}
        return retained

    @staticmethod
    def _partner_path_metadata(project, paths):
        if hasattr(project, "metadata_for_paths"):
            return [entry for offset in range(0, len(paths), 16)
                    for entry in project.metadata_for_paths(paths[offset:offset + 16])]
        return [entry for entry in project.snapshot()["files"] if entry["path"] in paths]

    async def _continue_partner_handoff(self, operation, target):
        # The profile intent is authoritative, even after its JSON config was
        # committed. A later user restore supersedes this transfer authority.
        latest = self.store.current_partner_intent(operation["provider"])
        if latest is None or latest["id"] != operation["id"]:
            target.update(state="superseded", reason=None)
            self.store.update_partner_target(operation["id"], target)
            return
        if target["state"] == "blocked":
            return
        try:
            snapshot = self.store.snapshot(target["room_id"])
        except RoomError as error:
            if error.code != "room_not_found":
                raise
            target.update(state="done", reason="room_deleted")
            self.store.update_partner_target(operation["id"], target)
            return
        if (snapshot.get("current_run", {}).get("id") != target["run_id"]):
            target.update(state="superseded", reason="partner_handoff_binding_changed")
        elif snapshot["room"]["lifecycle_state"] != "active" or snapshot["room"].get("stop_requested") or (snapshot.get("objective") or {}).get("status") not in {"running", "checkpoint"}:
            target["reason"] = "objective_paused" if (snapshot.get("objective") or {}).get("status") == "paused" else "room_not_active"
        else:
            await self._advance_partner_handoff(operation, target, snapshot)
        self.store.update_partner_target(operation["id"], target)

    def _check_partner_retained(self, operation, target):
        state = self.store.native_workspace(target["room_id"], operation["provider"])
        frozen = target.get("source_state")
        if frozen is None:
            return None, {"files": [], "blocked": []}
        if state is None or any(state[key] != frozen[key] for key in frozen):
            raise RoomError("partner_handoff_binding_changed")
        archive = state.get("partial_archive")
        allowed = sorted(set(target["paths"]) | set(archive["paths"] if archive else []))
        changes = native_workspace.collect_changes(state["project"], state, allowed, resolved_conflicts=[])
        if changes["blocked"] or self._native_metadata_observation(state, changes, target["paths"], [])["files"] != target["observation"]["files"]:
            raise RoomError("native_recovery_unpublished_changes")
        if archive and self._native_metadata_observation(state, changes, archive["paths"], [])["files"] != archive["observation"]["files"]:
            raise RoomError("native_recovery_unpublished_changes")
        return state, {"files": [file for file in changes["files"] if file["path"] in target["paths"]], "blocked": []}

    async def _advance_partner_handoff(self, operation, target, snapshot):
        room_id = target["room_id"]
        if target["state"] == "inspecting":
            job = next((job for job in snapshot["jobs"] if job["id"] == target["inspection_job_id"]), None)
            if job is None or job["status"] not in {"queued", "working", "completed"}:
                target.update(state="blocked", reason=job["error"] if job else "partner_handoff_binding_changed")
            return
        if target["state"] == "blocked":
            return  # A real failed audit is not an automatic work replay.
        source_state, changes = self._check_partner_retained(operation, target)
        if target["retained_files"]:
            reason = self.store.partner_handoff_identity_reason(operation, target)
            if reason:
                raise RoomError(reason)
        if target["state"] == "inspected":
            receiver = target["receiver"]
            state = self.store.native_workspace(room_id, receiver)
            collected = native_workspace.collect_changes(state["project"], state, target["paths"], resolved_conflicts=[])
            if collected["blocked"] or self._native_metadata_observation(state, collected, target["paths"], [])["files"] != target["inspection_observation"]["files"]:
                raise RoomError("native_recovery_unpublished_changes")
        else:
            available = set(self.partner_manager.available_ids())
            choices = [member["id"] for member in snapshot["members"] if member["id"] in available
                       and (not member["identity_uncertain"] or target.get("resume_own") and member["id"] == operation["provider"])]
            if target.get("resume_own"):
                choices = [provider for provider in choices if provider == operation["provider"]]
            try:
                blocked = await self._guard_objective_availability(choices, (snapshot.get("objective") or {}).get("execution_policy")) if choices else []
            except RoomError as error:
                if error.code not in {"all_partners_quota_exhausted", "agent_quota_exhausted", "agent_quota_unconfirmed"}:
                    raise
                target.update(state="waiting_receiver", reason="no_available_partner" if error.code != "agent_quota_unconfirmed" else error.code)
                return
            choices = [provider for provider in choices if provider not in blocked]
            if not choices:
                target.update(state="waiting_receiver", reason="no_available_partner")
                return
            receiver = next((provider for provider in choices if not any(job["provider"] == provider and job["status"] in {"queued", "working"} for job in snapshot["jobs"])), None)
            if receiver is None:
                target.update(state="waiting_receiver", reason="partner_receiver_busy")
                return
            target["receiver"] = receiver
        project = self._project(room_id) if snapshot["room"]["mode"] in PROJECT_MODES else None
        current = project_metadata(project) if project else {"files": [], "revision": None}
        files = (self._partner_path_metadata(project, target["paths"]) if project else [])
        actual = {file["path"]: file for file in files}
        if target.get("binding") and any(actual.get(file["path"], {}).get("sha256") != file["sha256"] for file in target["binding"]["files"]):
            raise RoomError("partner_handoff_binding_changed")
        if target["retained_files"] and target["state"] != "inspected":
            previous = self.store.native_workspace(room_id, receiver)
            if previous and receiver != operation["provider"]:
                archive = previous.get("partial_archive")
                existing = native_workspace.collect_changes(previous["project"], previous, archive["paths"] if archive else [], resolved_conflicts=[])
                if (existing["blocked"] or existing["files"] and not archive or previous.get("conflicts")
                        or archive and self._native_metadata_observation(previous, existing, archive["paths"], [])["files"] != archive["observation"]["files"]):
                    raise RoomError("native_recovery_unpublished_changes")
            prepared = await self._lifecycle_thread(self._prepare_partner_receiver, room_id, project,
                                                   current["revision"], source_state["project"], changes["files"])
            fresh = native_workspace.collect_changes(prepared["project"], prepared, target["paths"], resolved_conflicts=[])
            target["inspection_observation"] = self._native_metadata_observation(prepared, fresh, target["paths"], [])
            target["previous_receiver_project"] = previous["project"] if previous else None
            try:
                target["inspection_job_id"] = self.store.queue_partner_inspection(operation["id"], target, receiver, prepared)
            except BaseException:
                self._discard_partial_receiver(room_id, receiver, prepared)
                raise
            target.update(state="inspecting", reason=None)
            self.store.update_partner_target(operation["id"], target)
            self._wake(room_id)
            return
        self.store.transfer_partner_tasks(operation["id"], target, receiver, files, current["revision"])
        target.update(state="done", reason=None)
        if source_state is not None and target["retained_files"]:
            source_state["partial_archive"] = {"paths": target["paths"], "observation": target["observation"],
                "source_provider": operation["provider"], "operation_id": operation["id"], "receiver": receiver, "run_id": target["run_id"]}
            if receiver != operation["provider"]:
                self.store.save_native_workspace(room_id, operation["provider"], source_state)
        self._wake(room_id)

    def _prepare_partner_receiver(self, room_id, project, revision, source, changes):
        root = self.workspace.parent / "native-transfers" / room_id / str(uuid4())
        root.mkdir(mode=0o700, parents=True)
        export = root / "canonical"
        try:
            manifest = project.materialize_snapshot(export, revision)
            prepared = native_workspace.prepare_retained_workspace(root / "receiver", export, manifest, source, changes,
                                                                    baseline_packs=self._baseline_packs(room_id))
            prepared.update(revision=manifest["revision"], index_sha256=manifest["index_sha256"], blocked=[])
            return prepared
        except BaseException:
            import shutil
            shutil.rmtree(root)
            raise
        finally:
            import shutil
            if export.exists():
                shutil.rmtree(export)

    async def check_partner(self, partner_id):
        self._available()
        if self.partner_manager is None:
            raise RoomError("partner_management_unavailable")
        await self.partner_manager.check(partner_id)
        self._sync_partners()
        self._partner_account_changed([partner_id])
        return await self.list_partners()

    def _partner_home(self, provider):
        """The CLI home a profile currently uses; None is the shared local login."""
        if self.partner_manager is None:
            return None
        try:
            return self.partner_manager.account_home(provider)
        except PartnerError:
            return None

    def _earlier_session_log(self, job, adapter, cwd):
        """The log the partner's CLI kept for the session before this one, when a milestone ended it; else None.

        Found where each CLI keeps it (session_context, kimi_acp, dsh_acp), under
        the account home that session ran in. Only a regular file is named, and
        only when the transport can let the CLI read it; nothing is copied.
        """
        session_id = job.get("earlier_session_id")
        if not session_id or not self._native_earlier_log:
            return None
        home = self._session_home(job["room_id"], job["provider"], session_id)
        try:
            cwd = Path(cwd).resolve(strict=True)
            if adapter == "claude":
                path = session_context.claude_session_file(adapters.native_home("claude", home), cwd, session_id)
            elif adapter == "codex":
                path = session_context.codex_rollout(adapters.native_home("codex", home), session_id)
            elif adapter == "kimi":
                from .kimi_acp import session_wire
                path = session_wire(cwd, session_id, home=home)
            elif adapter == "dsh":
                from .dsh_acp import session_tree
                path = session_tree(adapters.native_home("dsh", home), session_id, cwd).get(session_id)
            else:
                return None
            if path is None or not stat.S_ISREG(os.stat(path, follow_symlinks=False).st_mode):
                return None
        except (OSError, ValueError, RuntimeError):
            return None  # A log the host cannot find is left out; the call goes on without it.
        return str(path)

    def _session_home(self, room_id, provider, session_id):
        home = self.store.native_session_account_home(room_id, provider, session_id)
        return Path(home) if home is not None else None

    def _session_home_argument(self, room_id, provider, session_id):
        home = self._session_home(room_id, provider, session_id)
        return {"home": home} if home is not None else {}

    @staticmethod
    async def _with_account_home(adapter, home, operation, endpoint=None):
        # Every child of this call, including auth checks and resumed sessions,
        # inherits the profile's home; nothing else changes the environment.
        # An API model partner also binds its key reference, so only its own
        # tool's child receives the key.
        with adapters.account_home(adapter, home, endpoint):
            return await operation

    def _partner_endpoint(self, provider):
        """The endpoint an API model partner's calls bind; None for everyone else."""
        if self.partner_manager is None:
            return None
        try:
            return self.partner_manager.api_endpoint(provider)
        except PartnerError:
            return None

    # What a pay-per-use partner's call proved about its key or balance.
    _API_FAULTS = {"api_key_rejected": "api_key_rejected", "subscription_limit_reached": "api_balance_exhausted"}

    def _record_api_call(self, provider, outcome, runtime_kwargs):
        """Price a finished or cancelled call of an API model partner and keep what it proved.

        Recorded as soon as the call returns, whatever the room then makes of
        the reply: the provider charged for it either way. A call whose prompt
        never left is not a call. A refused key or an empty balance holds the
        partner until its check passes again. Never stops the job.
        """
        if self.partner_manager is None:
            return
        try:
            if isinstance(outcome, adapters.ApiKeyUnavailable):
                self.partner_manager.record_api_fault(provider, "api_key_unavailable")
                return
            observation = (outcome.get("native_execution") if isinstance(outcome, dict)
                           else getattr(outcome, "native_execution", None))
            if prompt_never_sent(observation):
                return
            api_usage = outcome.get("api_usage") if isinstance(outcome, dict) else getattr(outcome, "api_usage", None)
            model = (runtime_kwargs.get("runtime_settings") or {}).get("model")
            self.partner_manager.record_api_spend(provider, (api_usage or {}).get("by_model"), model)
            fault = self._API_FAULTS.get(outcome.get("failure_code")) if isinstance(outcome, dict) else None
            if fault is not None:
                self.partner_manager.record_api_fault(provider, fault)
        except (PartnerError, OSError, ValueError, TypeError, KeyError, AttributeError):
            pass

    async def set_partner_account_source(self, partner_id, source):
        """Switch a profile between the local login and its own CLI home.

        Refused while the profile is working anywhere: a running call keeps the
        home it started with. Existing rooms still pass the account gate before
        every dispatch, and a session created in the other home is not resumed.
        """
        self._available()
        if self.partner_manager is None:
            raise RoomError("partner_management_unavailable")
        if self.store.provider_working(partner_id) or any(
                key[1] == partner_id and not task.done() for key, task in self._workers.items()):
            raise RoomError("partner_account_source_busy")
        self.partner_manager.set_account_source(partner_id, source)
        self._runtime_catalogs.pop(self.partner_manager.account_scope(partner_id), None)
        self._partner_account_changed([partner_id])
        return await self.list_partners()

    def _task_capabilities(self, provider):
        spec = self.registry.get(provider)
        return spec.task_capabilities if spec is not None else ()

    def _account_workloads(self):
        """Unreadable settings must not stop scheduling; every partner is then an ordinary account."""
        try:
            return self.partner_manager.workload_profiles()
        except PartnerError:
            return {}

    def _account_capacity(self):
        """Unreadable accounts must not stop scheduling; what is left is then simply unknown."""
        try:
            return self.partner_manager.capacity_left()
        except PartnerError:
            return {}

    def _parallel_limits(self):
        """Unreadable settings must not stop scheduling; every partner then works on one task at a time."""
        try:
            return self.partner_manager.parallel_limits()
        except PartnerError:
            return {}

    async def set_partner_parallel_limit(self, partner_id, limit):
        self._available()
        if self.partner_manager is None:
            raise RoomError("partner_management_unavailable")
        self.partner_manager.set_parallel_limit(partner_id, limit)
        return await self.list_partners()

    async def set_partner_api_model(self, partner_id, api_model):
        """Edit an API model partner's prices, caps, models or key location."""
        self._available()
        if self.partner_manager is None:
            raise RoomError("partner_management_unavailable")
        self.partner_manager.set_api_model(partner_id, api_model)
        self._sync_partners()
        self._partner_account_changed([partner_id])
        return await self.list_partners()

    async def set_partner_workload(self, partner_id, level):
        self._available()
        if self.partner_manager is None:
            raise RoomError("partner_management_unavailable")
        self.partner_manager.set_workload(partner_id, level)
        return await self.list_partners()

    async def set_partner_appearance(self, partner_id, bean_style):
        self._available()
        if self.partner_manager is None:
            raise RoomError("partner_management_unavailable")
        self.partner_manager.set_appearance(partner_id, bean_style)
        # Only refresh directory metadata; frozen task and session records stay intact.
        self._sync_partners()
        return await self.list_partners()

    async def refresh_partner_account(self, partner_id):
        self._available()
        if self.partner_manager is None:
            raise RoomError("partner_management_unavailable")
        await self.partner_manager.refresh_account(partner_id)
        return await self.list_partners()

    async def refresh_partners(self):
        self._available()
        if self.partner_manager is None:
            raise RoomError("partner_management_unavailable")
        self.partner_manager.refresh_discovery()
        await self.partner_manager.refresh_setup()
        self.partner_manager.adopt_ready_tool()
        self._sync_partners()
        return await self.list_partners()

    async def native_login_operation(self, adapter, action="get", operation_id=None):
        return await self._native_setup_operation("native_login", adapter, action, operation_id)

    async def native_install_operation(self, adapter, action="get", operation_id=None):
        return await self._native_setup_operation("native_install", adapter, action, operation_id)

    async def _native_setup_operation(self, kind, adapter, action, operation_id):
        self._available()
        if self.partner_manager is None:
            raise RoomError("partner_management_unavailable")
        runner = getattr(self.partner_manager, kind)
        try:
            if action == "start":
                operation = runner.start(adapter)
            elif action == "cancel":
                operation = await runner.cancel(adapter, operation_id)
            else:
                operation = runner.snapshot(adapter)
        except ValueError as error:
            raise RoomError(str(error)) from None
        return {"operation": operation}

    async def configure_partner(self, partner_id, connection):
        self._available()
        if self.partner_manager is None:
            raise RoomError("partner_management_unavailable")
        self.partner_manager.configure(partner_id,connection)
        self._sync_partners()
        self._partner_account_changed([partner_id])
        return await self.list_partners()

    def _runner(self):
        if self._runner_instance is None:
            from .python_runner import PythonRunner
            self._runner_instance = PythonRunner(self.workspace.parent / "python-runner")
        return self._runner_instance

    async def _execution_ready(self):
        try:
            ready = await self._runner().ready()
            return {"available": ready.get("available") is True,
                    "reason": ready.get("reason") if isinstance(ready.get("reason"), str) else None}
        except Exception:
            return {"available": False, "reason": "runner_unavailable"}

    def _project(self, room_id, *, create=False):
        workspace = self._projects.get(room_id)
        if workspace is None:
            root = self.workspace.parent / "project-artifacts"
            # Only fresh room creation may initialize files. History reads must
            # not silently replace a missing/corrupt repository with an empty one.
            mode = self.store.snapshot(room_id, events=False)["room"]["mode"]
            if mode in {"project_folder", "native_project"}:
                workspace = FolderWorkspace(self.workspace.parent / "folder-artifacts", room_id, create=create)
            else:
                workspace = ProjectWorkspace(root, room_id, create=create,
                                             kind="text" if mode in {"project_files","text_artifacts"} else "python",
                                             allow_new_text_files=mode == "text_artifacts")
            # A display read on a thread may have opened it meanwhile: every caller uses the first one kept.
            with self._shared_lock:
                workspace = self._projects.setdefault(room_id, workspace)
        return workspace

    def _snapshot(self, room_id, *, list_view=False, poll=False, metadata_only=False, trace=None):
        """poll=True only for display reads: can_recover_native may then come
        from _recovery_display's cached audit. Every action keeps poll=False.
        trace, a _ReadTrace, is told how long each part of the read took."""
        lap = trace.lap if trace is not None else _no_lap
        order = next(self._snapshot_order)   # which read judged the room later (see _stop_kinds below)
        # A display read only looks at the events, so it shares the decoded ones.
        snapshot = self.store.snapshot(room_id, events=not list_view, shared_events=poll and metadata_only)
        for workspace in snapshot["native_workspaces"]:
            workspace["workspace_id"] = workspace["provider"]
        snapshot["member_invitation"] = self._member_invitation(snapshot)
        lap("store")
        # A copy of the workers: a display read may run on a thread (see _display_read).
        active = snapshot["room"]["id"] in self._captures or any(room == snapshot["room"]["id"] and not worker.done()
                     for (room, _), worker in list(self._workers.items()))
        execution = self._executions.get(snapshot["room"]["id"])
        active = active or (execution is not None and not execution.done())
        # A list row shows the outcome's state and nothing else of the files.
        read_files = not list_view or _outcome_reads_files(snapshot, active)
        if snapshot["room"]["mode"] in PROJECT_MODES and read_files:
            try:
                workspace = self._project(snapshot["room"]["id"])
                if (metadata_only or list_view) and isinstance(workspace, FolderWorkspace):
                    project, digest = workspace.display_snapshot()
                elif not poll and isinstance(workspace, FolderWorkspace):
                    # What an action reads: the files' metadata and the exact
                    # digest of the full snapshot, never the project's text. A
                    # long room's is gigabytes, and every call that ended read
                    # it whole several times (2026-12-29: the service swung
                    # between 3 and 9 GB). No action reads a file's text from here.
                    project, digest = workspace.metadata_with_digest()
                else:
                    project = workspace.snapshot()
                    digest = _project_digest(project)
                snapshot["project"] = {"available": True, **project,
                                       "snapshot_sha256": digest,
                                       "execution": ("sandboxed_unittest" if snapshot["room"]["mode"] == "python_sandbox" and not read_only(snapshot["room"]["work_mode"], snapshot["room"].get("runtime_settings"))
                                                     else "disabled"),
                                       "execution_reason": (("plan_read_only" if snapshot["room"]["work_mode"] == "plan" else "permission_read_only") if read_only(snapshot["room"]["work_mode"], snapshot["room"].get("runtime_settings")) else
                                                            None if snapshot["room"]["mode"] == "python_sandbox" else "not_requested")}
                lap("project")
                if snapshot["room"]["mode"] == "native_project":
                    paths = sorted({path for task in (snapshot.get("team") or {}).get("tasks", []) for path in task["write_paths"]})
                    metadata = _metadata_in_batches(self._project(room_id), paths)
                    changed = {file["path"]: file for file in project["files"]}
                    changed.update({file["path"]: changed.get(file["path"], file) for file in metadata})
                    snapshot["project"]["files"] = list(changed.values())
                    snapshot["project"].update(execution="native_tools", execution_reason=None)
                    lap("write_paths")
                    if trace is not None:
                        trace.counts["write_paths"] = len(paths)
                    # Saved publication warnings are history. Display only private
                    # bytes that still differ from the canonical project.
                    for workspace in snapshot["native_workspaces"]:
                        if not workspace["blocked"] and not workspace["conflicts"]:
                            continue
                        state = self.store.native_workspace(room_id, workspace["provider"])
                        if not isinstance(state, dict):
                            continue  # A disappearing tree provides no proof to clear its warning.
                        try:
                            pending_paths = sorted({item["path"] for item in [*workspace["blocked"], *workspace["conflicts"]]}
                                                   - changed.keys())
                            changed.update({file["path"]: file for file in _metadata_in_batches(
                                self._project(room_id), pending_paths)})
                            projection = native_workspace.pending_blocked(state,
                                {path: file["sha256"] for path, file in changed.items()})
                        except (native_workspace.NativeWorkspaceError, ProjectWorkspaceError, OSError):
                            continue  # Display auditing must preserve unknown warnings, not break the room.
                        workspace.update(projection)
                        workspace["state"] = "blocked" if workspace["blocked"] or workspace["conflicts"] else "ready"
                    lap("native_workspaces")
            except (RoomError, ProjectWorkspaceError) as error:
                snapshot["project"] = {"available": False, "error": error.code, "execution": "disabled"}
            lap("project")
        if active:
            snapshot["room"].update(lifecycle_can_change=False, lifecycle_blocked_reason="room_lifecycle_busy")
        if snapshot.get("objective") and read_files:
            project = snapshot.get("project") or {}
            actual = {file["path"]: file for file in project.get("files", [])}
            deliveries = self.store.objective_deliveries(room_id)
            if snapshot["room"]["mode"] == "native_project" and project.get("available"):
                # An assessment run has no tasks of its own. Earlier delivered
                # unchanged source files still need exact current-head proof.
                paths = sorted({file["path"] for file in deliveries} - actual.keys())
                actual.update({file["path"]: file for file in _metadata_in_batches(self._project(room_id), paths)})
            # A file an unfinished task is reworking is checked once that task
            # delivers; until then it is neither verified nor a mismatch.
            reworking = {path for task in (snapshot.get("team") or {}).get("tasks", [])
                         if task["status"] not in {"accepted", "self_checked", "withdrawn", "cancelled"}
                         for path in task.get("write_paths") or []}
            files = [{**file, "verified": actual.get(file["path"], {}).get("sha256") == file["sha256"],
                      **({"reworking": True} if file["path"] in reworking else {})}
                     for file in deliveries]
            for file in files:
                if file["run_id"] == (snapshot.get("current_run") or {}).get("id"):
                    file.update(revision=project.get("revision"), digest=project.get("snapshot_sha256"))
            snapshot["objective"]["delivery"] = {
                "revision": project.get("revision"), "digest": project.get("snapshot_sha256"), "total": len(files),
                "files": files, "verified": all(file["verified"] or file.get("reworking") for file in files),
                "missing_or_changed": [{"path": file["path"], "expected_sha256": file["sha256"],
                                        "reason": "changed" if file["path"] in actual else "missing"}
                                       for file in files if not file["verified"] and not file.get("reworking")]}
            lap("objective")
            if trace is not None:
                trace.counts["deliveries"] = len(files)
        # Whose account the room waits on, when nobody else can carry on (see _account_refused).
        snapshot["account_refused_by"] = self._account_refused(snapshot)
        snapshot["collaboration"] = collaboration_view(snapshot, active=active)
        text_failure = self.store.host_text_failure(room_id)
        if text_failure and not text_failure.get("local_response"):
            # Keep the original host checkpoint and failed jobs in history. A
            # host validation rejection is recoverable state, not a question.
            snapshot["objective"].update(status="interrupted", stop_reason=text_failure["code"],
                                         interruption_kind="host_result_validation")
            snapshot["room"]["status"] = "interrupted"
            outcome = snapshot["collaboration"]["outcome"]
            outcome["state"] = "interrupted"
            explanation = (("reason", "审核被旧的负责人校验误拒，原任务和已提交结果仍保留。"),
                           ("next_action", "继续后只补审核，不会重复执行已完成的工作。")) if text_failure.get("review_only") else (
                           ("reason", "结果提交没有通过格式校验，原任务和结果仍保留。"),
                           ("next_action", "继续后由伙伴重新提交并核对，不需要你做额外决定。"))
            for field, text in explanation:
                outcome[field] = text
                outcome[field + "_i18n"] = {"parts": [{"key": text, "params": {}}]}
        lap("collaboration")
        if list_view:
            # The room list reads only the outcome, objective and activity. Run
            # controls and their private-tree recovery audit are per-room reads.
            snapshot["room"]["work_activity"] = self._room_work_activity(snapshot, self.store.job_roles(room_id))
            return snapshot
        if snapshot["current_run"]:
            run = snapshot["current_run"]
            identity_unknown = self.store.continuation_identity_unknown(room_id)
            native_recovery_required = (snapshot["room"]["mode"] == "native_project"
                                        and self.store.native_continuation_requires_recovery(room_id))
            source_plan = self._source_plan(snapshot)
            run["source_plan"] = ({key: value for key, value in source_plan.items() if key != "tasks"}
                                  if source_plan else None)
            if snapshot["room"]["mode"] in PROJECT_MODES:
                run["revision"] = (snapshot.get("project") or {}).get("revision")
                run["digest"] = (snapshot.get("project") or {}).get("snapshot_sha256")
            else:
                result = [{key:task[key] for key in ("id","title","write_paths","result_version","result_digest")}
                          for task in snapshot["team"]["tasks"]]
                run["revision"] = None
                run["digest"] = hashlib.sha256(json.dumps(result,sort_keys=True,ensure_ascii=True).encode()).hexdigest()
            pending = active or any(job["status"] in {"queued","working"} for job in snapshot["jobs"])
            complete = (snapshot["collaboration"]["outcome"]["state"] in {"ready_for_user","accepted","round_accepted"} and not pending)
            run.update(can_accept=complete and run["accepted_at"] is None,
                       can_continue=complete,
                       can_retry=snapshot["team"]["phase"] in {"stopped","unknown","interrupted","cancelled"}
                                 and not pending and not native_recovery_required
                                 and not self._team_cleanup_unknown(snapshot))
            run["can_fork"] = self._fork_unavailable(snapshot, active=active) is None
            clean_idle = (not pending and not self._team_cleanup_unknown(snapshot)
                          and self.store.stage_cleanup_confirmed(room_id)
                          and snapshot["room"]["lifecycle_state"] == "active")
            objective = snapshot.get("objective")
            restartable_phases = {"stopped", "cancelled", "interrupted"}
            if snapshot["room"]["mode"] != "native_project" and continues_automatically(snapshot["team"].get("stop_reason")):
                # Replies apply nothing until accepted; a recoverable failure
                # outside a native project has no scene to preserve.
                restartable_phases.add("unknown")
            run["can_restart_objective"] = bool(clean_idle and snapshot["team"]["phase"] in restartable_phases
                                                and snapshot["cancellation_confirmed"] is not False
                                                and not identity_unknown and not native_recovery_required)
            run["restart_objective_reason"] = None if run["can_restart_objective"] else (
                "session_identity_unknown" if identity_unknown else "native_recovery_required" if native_recovery_required else
                "team_cleanup_unconfirmed" if not clean_idle else "objective_restart_unavailable")
            native_supported = all(native_spec_supported(self.registry.get(member["id"]))
                                   for member in snapshot["members"])
            run["can_native_handoff"] = bool(clean_idle and native_supported and snapshot["room"]["mode"] == "project_folder"
                and snapshot["room"].get("project_id") and not identity_unknown)
            run["native_handoff_reason"] = None if run["can_native_handoff"] else (
                "team_cleanup_unconfirmed" if not clean_idle else "session_identity_unknown" if identity_unknown
                else "native_adapter_unsupported" if not native_supported else "native_handoff_unavailable")
            lap("run")
            recovery_reason = (self.store.native_recovery_reason(room_id) if snapshot["room"]["mode"] == "native_project"
                               else "native_recovery_unavailable")
            recovery_requirements = (self.store.native_recovery_requirements(room_id)
                                     if snapshot["room"]["mode"] == "native_project" else {})
            help_repair = recovery_requirements.get("help_repair")
            if recovery_reason is None and help_repair:
                _, recovery_reason = self._recovery_display(
                    snapshot, recovery_requirements, "help_repair",
                    lambda view: self._audit_native_help_repair(view, help_repair), reuse=poll)
            recovery_partial_works, recovery_attestation = None, None
            if recovery_reason is None and recovery_requirements.get("eligible") and not help_repair:
                audited, recovery_reason = self._recovery_display(
                    snapshot, recovery_requirements, "recovery",
                    lambda view: self._audit_native_recovery(view), reuse=poll)
                if audited is not None:
                    _, recovery_attestation, _, recovery_partial_works = audited
            partial = (self.store.native_partial_recovery_candidate(room_id)
                       if snapshot["room"]["mode"] == "native_project" else None)
            nonwork = self.store.native_nonwork_recovery_candidate(room_id) if snapshot["room"]["mode"] == "native_project" else None
            permission_restore = self.store.native_nonwork_permission_candidate(room_id) if snapshot["room"]["mode"] == "native_project" else None
            run["native_recovery_kind"] = ("native_quota_checkpoint" if recovery_requirements.get("quota_checkpoint") else "native_context_limit" if recovery_requirements.get("context_limit") else "host_nonwork_permission" if permission_restore else "nonwork_metadata" if nonwork
                                           else "partial_work" if partial or help_repair
                                           else "unconfirmed_restart" if recovery_requirements.get("unconfirmed_restart") else None)
            quota_works = [item for item in recovery_partial_works or [] if item.get("quota_failure_receipt")]
            run["native_quota_failure"] = ({"source_job_id": quota_works[0]["candidate"]["job_id"],
                "provider": quota_works[0]["candidate"]["provider"], "reason": "provider_quota_exhausted", "http_status": 429}
                if quota_works else None)
            if recovery_attestation and recovery_attestation.get("recovery_kind") == "native_quota_checkpoint":
                quota_source = recovery_attestation["candidate"]
                run["native_quota_failure"] = {"source_job_id": quota_source["job_id"], "provider": quota_source["provider"],
                    "reason": "provider_quota_exhausted", "phase": quota_source["phase"]}
            if run["native_quota_failure"] is None:
                known_quota = next((item for item in reversed(snapshot["native_executions"])
                    if item["run_id"] == run["id"] and item["phase"] in {"checkpoint", "checkpoint_review"}
                    and item.get("status") == "failed"
                    and (item.get("failure_diagnostic") or {}).get("reason") == "provider_quota_exhausted"), None)
                if known_quota:
                    run["native_quota_failure"] = {"source_job_id": known_quota["job_id"], "provider": known_quota["provider"],
                        "reason": "provider_quota_exhausted", "phase": known_quota["phase"]}
            handoff = getattr(self, "_quota_handoffs", {}).get(room_id)
            run["native_quota_handoff"] = ({key: handoff[key] for key in ("state", "reason", "source_job_id")}
                if handoff and handoff["run_id"] == run["id"] else None)
            receiver = self._partial_recovery_receiver(snapshot) if partial else None
            run["native_recovery_source_provider"] = partial["provider"] if partial else None
            run["native_recovery_provider"] = receiver
            if partial and recovery_reason is None and receiver is None:
                recovery_reason = self._partial_recovery_unavailable_reason(snapshot)
            if active and recovery_reason is None:
                recovery_reason = "native_recovery_cleanup_unconfirmed"
            run.update(can_recover_native=recovery_reason is None, native_recovery_reason=recovery_reason)
            scope_candidates = (self.store.native_scope_retry_candidates(room_id)
                                if snapshot["room"]["mode"] == "native_project" else [])
            if scope_candidates:
                # This is permission to attempt an explicit continuation, not
                # an S/D verdict. The POST performs the full audit and CAS.
                run["native_scope_retry"] = {"reason": None,
                    "existing_partial_has_changes": (any(item["observation"]["changed_paths"] for item in recovery_partial_works)
                                                     if recovery_partial_works is not None else None)}
            lap("recovery")
            reassessment_reason = self.store.objective_reassessment_reason(room_id)
            if active and reassessment_reason is None:
                reassessment_reason = "team_cleanup_unconfirmed"
            run.update(can_reassess_objective=reassessment_reason is None, reassess_objective_reason=reassessment_reason)
            run["can_start_objective"] = bool(clean_idle and objective is None and snapshot["team"]["phase"] == "ready_for_user")
            run["objective_start_reason"] = (None if run["can_start_objective"] else
                                              "objective_already_started" if objective else "team_run_not_ready")
            next_step = objective.get("next_step") if objective else None
            binding = {"run_id": run["id"], "revision": run["revision"], "digest": run["digest"]}
            if (objective and objective["status"] == "needs_user" and next_step and next_step.get("question")
                    and next_step["binding"] == binding):
                question_event = next((event for event in reversed(snapshot["events"])
                    if event["kind"] == "objective_checkpoint_finished" and event.get("run_id") == run["id"]
                    and event.get("objective_id") == objective["id"] and event.get("decision") == "needs_user"
                    and event.get("sender") == "system"), None)
                next_step["question_source"] = ({key: question_event.get(key) for key in ("seq", "sender", "job_id", "created_at")}
                                                if question_event else None)
            run["can_start_suggested_goal"] = bool(clean_idle and next_step and next_step.get("goal")
                                                   and next_step["scope"] == "new_goal" and next_step["binding"] == binding
                                                   and objective["status"] in {"complete", "needs_user"})
            if objective:
                run["execution_policy"] = objective["execution_policy"]
            if snapshot["room"]["lifecycle_state"] != "active":
                run.update(can_accept=False, can_continue=False, can_retry=False, can_fork=False)
            snapshot["runs"] = [{**item, **run} if item["id"] == run["id"] else item for item in snapshot["runs"]]
            lap("run")
        continuation = self._natural_continuation(snapshot)
        snapshot["continuation"] = ({key: continuation[key] for key in ("can_send", "reason", "binding")}
                                    if continuation is not None else None)
        if continuation is not None:
            snapshot["continuation"]["recipients"] = {}
            for member in snapshot["members"]:
                recipient = self._natural_continuation(snapshot, target=member["id"])
                snapshot["continuation"]["recipients"][member["id"]] = {
                    key: recipient[key] for key in ("can_send", "reason")}
        lap("continuation")
        snapshot["stop_kind"] = self._stop_kind(snapshot, continuation)
        # A kept scene the host has recovered, or a task it has tried, as often as it will:
        # the page says why it waits.
        recovery, budget = snapshot.pop("kept_scene_recovery", None), snapshot.pop("task_budget", None)
        snapshot["auto_recovery"] = (recovery if (recovery or {}).get("spent") else
                                     {key: budget[key] for key in ("code", "attempts", "limit", "spent")}
                                     if (budget or {}).get("spent") else None)
        if snapshot["stop_kind"] == "auto":
            # How often this same stop has already been continued, and when the next attempt is due.
            scheduled = self._auto_continues.get(snapshot["room"]["id"])
            current = scheduled is not None and scheduled["key"][0] == (snapshot.get("current_run") or {}).get("id")
            snapshot["auto_continue"] = {
                "repeats": max(self.store.auto_continue_state(snapshot["room"]["id"])[1], (budget or {}).get("continues", 0)),
                "next_at": scheduled["at"] + scheduled["delay"] if current and scheduled["delay"] is not None else None}
        # The room list shows this judgement. A read on a thread (see _display_read)
        # that began before another never replaces what the later one judged.
        judged = (self._stop_kind_key(snapshot), snapshot["stop_kind"])
        with self._shared_lock:
            if order >= self._stop_kind_orders.get(snapshot["room"]["id"], -1):
                self._stop_kinds[snapshot["room"]["id"]] = judged
                self._stop_kind_orders[snapshot["room"]["id"]] = order
        snapshot["room"]["work_activity"] = self._room_work_activity(snapshot, self.store.job_roles(snapshot["room"]["id"]))
        lap("activity")
        return snapshot

    @staticmethod
    def _stop_kind_key(snapshot):
        return ((snapshot.get("current_run") or {}).get("id"), (snapshot.get("team") or {}).get("stop_reason"),
                (snapshot.get("objective") or {}).get("status"))

    def _listed_stop_kind(self, snapshot):
        """The list never runs the full read (its private-tree audit), so an
        automatic continue shows only once the room's own read judged this
        same stop; a quota wait needs no continuation to judge."""
        if self._quota_handoff_waiting(snapshot):
            return "quota_wait"
        candidate = self._stop_kind_candidate(snapshot)
        if candidate != "auto":
            return candidate
        if self._auto_continue_refused_for_quota(snapshot):
            return "quota_wait"
        cached = self._stop_kinds.get(snapshot["room"]["id"])
        if cached and cached[0] == self._stop_kind_key(snapshot):
            return cached[1]
        # The host has already scheduled its own continue for exactly this stop.
        scheduled = getattr(self, "_auto_continues", {}).get(snapshot["room"]["id"])
        team = snapshot.get("team") or {}
        if (scheduled and snapshot.get("current_run") and scheduled["key"] == (snapshot["current_run"]["id"], team.get("stop_reason"))
                and (scheduled["task"] is None or not scheduled["task"].done())):
            if continues_after_recovery_audit(team.get("stop_reason")) and self._recovery_waits_for_quota(
                    snapshot, self.store.native_recovery_reason(snapshot["room"]["id"])):
                return "quota_wait"
            return "auto"
        return None

    @staticmethod
    def _recovery_waits_for_quota(snapshot, recovery_reason):
        """A kept scene resumes only through native recovery. While no partner has
        quota to take it, the host's continue is refused each time, so the room
        waits for quota rather than continuing "right away"."""
        policy = (snapshot.get("objective") or {}).get("execution_policy") or {}
        return bool(continues_after_recovery_audit((snapshot.get("team") or {}).get("stop_reason"))
                    and recovery_reason == "agent_quota_exhausted" and policy.get("quota_failover"))

    @staticmethod
    def _stop_kind_candidate(snapshot):
        """The cheap half of _stop_kind: an active autonomous objective that
        stopped the way _schedule_auto_continue or _schedule_quota_wait resumes."""
        objective, team = snapshot.get("objective") or {}, snapshot.get("team") or {}
        policy = objective.get("execution_policy") or {}
        if (snapshot["room"]["lifecycle_state"] != "active" or policy.get("mode") != "autonomous"
                or objective.get("status") == "paused"):
            return None
        if objective.get("status") == "needs_user" and (objective.get("next_step") or {}).get("origin") == "task_block":
            blocked = [task for task in team.get("tasks") or [] if task.get("status") == "blocked"]
            recoverable = blocked and all(task.get("block_cause") == "coordination_required"
                                          or host_block_recoverable({"block_cause": task.get("block_cause"),
                                                                     "blocked_reason": task.get("blocked_reason")})
                                          for task in blocked)
            return "auto" if recoverable else None
        if team.get("phase") == "stopped" and team.get("stop_reason") == "all_partners_quota_exhausted":
            return "quota_wait" if policy.get("quota_failover") else None
        # Same phases as _schedule_auto_continue: quitting the app leaves it cancelled.
        if (objective.get("status") in {"stopped", "interrupted"} and team.get("phase") in {"stopped", "unknown", "interrupted", "cancelled"}
                and (continues_automatically(team.get("stop_reason")) or continues_after_recovery_audit(team.get("stop_reason")))):
            return "auto"
        return None

    def _auto_continue_refused_for_quota(self, snapshot):
        """The host already pressed 继续 on exactly this stop and was turned
        away because no partner has quota. Until one does, saying "about to
        continue" promises what cannot happen."""
        state = getattr(self, "_auto_continues", {}).get(snapshot["room"]["id"])
        return bool(state and state.get("refused") in _QUOTA_REFUSALS and snapshot.get("current_run")
                    and state["key"] == (snapshot["current_run"]["id"], (snapshot.get("team") or {}).get("stop_reason")))

    def _account_refused(self, snapshot):
        """The partner whose own account refused the call this stop came from,
        when no other partner can carry on without it. Pressing 继续 gets the
        same refusal until the user fixes that account, so the host does not
        keep pressing it for them; the user still can. With someone to carry
        on, the host continues without that partner (_schedule_auto_continue)."""
        if (snapshot.get("team") or {}).get("stop_reason") not in _ACCOUNT_REFUSAL_STOPS:
            return None
        refused = self.store.stop_refused_by(snapshot["room"]["id"])
        if refused is None or self.store.stop_refusal_successors(snapshot["room"]["id"]):
            return None
        return refused

    def _quota_handoff_waiting(self, snapshot):
        """A call that ran out of quota left retained work, and no partner,
        its own source included, has quota to take it yet."""
        objective, run = snapshot.get("objective") or {}, snapshot.get("current_run") or {}
        policy = objective.get("execution_policy") or {}
        handoff = getattr(self, "_quota_handoffs", {}).get(snapshot["room"]["id"])
        return bool(snapshot["room"]["lifecycle_state"] == "active" and policy.get("mode") == "autonomous"
                    and policy.get("quota_failover") and objective.get("status") in {"stopped", "interrupted"}
                    and handoff and handoff["run_id"] == run.get("id")
                    and handoff["state"] == "blocked" and handoff["reason"] == "agent_quota_exhausted")

    def _stop_kind(self, snapshot, continuation):
        """How a stopped objective resumes without the user, so the room page and
        the room list say the same thing: "auto", "quota_wait", or None when the
        next step is the user's."""
        if self._quota_handoff_waiting(snapshot):
            return "quota_wait"
        kind = self._stop_kind_candidate(snapshot)
        if kind != "auto":
            return kind
        if (snapshot["account_refused_by"] if "account_refused_by" in snapshot else self._account_refused(snapshot)):
            return None
        if (self._auto_continue_refused_for_quota(snapshot)
                or self._recovery_waits_for_quota(snapshot, (snapshot.get("current_run") or {}).get("native_recovery_reason"))):
            return "quota_wait"
        if (snapshot["objective"]["status"] != "needs_user"
                and (continuation is None or not continuation["can_send"]
                     or continuation["action"] not in self._auto_continue_actions(snapshot["team"].get("stop_reason")))):
            return None
        if (self._kept_scene_recovery(snapshot) or {}).get("spent") or (self._task_budget(snapshot) or {}).get("spent"):
            return None
        return kind

    def _task_budget(self, snapshot):
        """The host's own tries on the tasks this stop or block is about (stop_policy.TASK_AUTO_ATTEMPTS).

        Judged once per snapshot; a stop without a task has its own stop scope."""
        if "task_budget" not in snapshot:
            snapshot["task_budget"] = self.store.task_budget(snapshot["room"]["id"])
        return snapshot["task_budget"]

    def _kept_scene_recovery(self, snapshot):
        """How often the host recovered this kept scene, and whether that is all it will do.

        Judged once per snapshot; None when the stop is not a kept scene."""
        if "kept_scene_recovery" not in snapshot:
            code = (snapshot.get("team") or {}).get("stop_reason")
            scene = self.store.kept_scene(snapshot["room"]["id"]) if continues_after_recovery_audit(code) else None
            snapshot["kept_scene_recovery"] = scene and {
                "code": code, "attempts": scene["attempts"], "limit": _KEPT_SCENE_RECOVERIES,
                "spent": scene["attempts"] >= _KEPT_SCENE_RECOVERIES}
        return snapshot["kept_scene_recovery"]

    @staticmethod
    def _auto_continue_actions(code):
        """The continuations the host may press for this stop: a kept scene that
        an audit can release resumes only through fresh-session native recovery."""
        return {"recover-native"} if continues_after_recovery_audit(code) else {"restart-objective", "recover-native"}

    def _natural_continuation(self, snapshot, *, target="all", past_quota_wait=False):
        run, objective = snapshot.get("current_run"), snapshot.get("objective")
        if run is None:
            return None
        binding = {key: run[key] for key in ("revision", "digest")}
        binding["run_id"] = run["id"]
        action, reason = "message", None
        phase = snapshot["team"]["phase"]
        pending = any(item["status"] in {"queued", "working"} for item in snapshot["jobs"] + snapshot["executions"])
        if snapshot["room"]["lifecycle_state"] != "active":
            reason = "room_archived"
        elif objective and objective["status"] == "paused":
            action = "resume"
            if not pending and self._team_cleanup_unknown(snapshot):
                reason = "team_cleanup_unconfirmed"
        elif ((run.get("native_quota_handoff") or {}).get("state") in {"pending", "in_progress", "blocked"}
              and (run.get("native_quota_handoff") or {}).get("reason") != "cancelled"
              and snapshot["room"]["status"] != "cancelled"
              # A handoff blocked for anything but quota will not move by
              # itself: the message must start the room, not wait behind it.
              and ((run.get("native_quota_handoff") or {}).get("state") != "blocked"
                   or (run.get("native_quota_handoff") or {}).get("reason") in _HANDOFF_WAITS and not past_quota_wait)):
            action = "handoff-message"
        elif run.get("native_recovery_kind") == "host_nonwork_permission" and not pending:
            action = "recover-native"
            if not run.get("can_recover_native"):
                reason = run.get("native_recovery_reason")
        elif objective and objective.get("can_answer"):
            action = "answer"
        elif objective and objective["status"] == "complete":
            action = "followup-objective"
            if not run["can_reassess_objective"]:
                reason = run["reassess_objective_reason"]
                if reason == "agent_quota_exhausted" and self._recovered_quota_members(snapshot):
                    reason = None
        elif objective and objective["status"] == "awaiting_continue":
            action = "continue"
            if not (objective.get("next_step") or {}).get("can_start"):
                reason = "objective_continue_unavailable"
        elif (run.get("native_scope_retry") is not None and not pending
                and (not run.get("can_recover_native")
                     or run["native_scope_retry"]["existing_partial_has_changes"] is False)):
            action = "restart-objective"
            reason = run["native_scope_retry"]["reason"] or run.get("restart_objective_reason")
        elif run.get("native_recovery_kind") and not pending:
            action = "recover-native"
            if not run.get("can_recover_native"):
                reason = run.get("native_recovery_reason")
        elif phase in {"stopped", "unknown", "interrupted", "cancelled"}:
            native_recovery = (snapshot["room"]["mode"] == "native_project" and (
                run["can_recover_native"] or run.get("native_recovery_kind")
                or continues_after_recovery_audit(snapshot["team"].get("stop_reason"))
                or self.store.native_continuation_requires_recovery(snapshot["room"]["id"])))
            action = "recover-native" if native_recovery else "restart-objective"
            allowed = run["can_recover_native"] if native_recovery else run["can_restart_objective"]
            if not allowed:
                reason = run["native_recovery_reason"] if native_recovery else run["restart_objective_reason"]
        elif objective is None and phase == "ready_for_user":
            action = "objective"
            if not run["can_start_objective"]:
                reason = run["objective_start_reason"]
        if target not in {"all", "both"} and action in {"followup-objective", "restart-objective"}:
            action = "directed-objective"
            reason = self.store.directed_objective_reason(snapshot["room"]["id"], target)
        elif target not in {"all", "both"} and action == "recover-native" and phase in {"stopped", "unknown", "interrupted"}:
            reason = self._directed_native_recovery_reason(snapshot)
        dispatchable = set(self.store.dispatchable_member_ids(snapshot["room"]["id"]))
        if target not in {"all", "both"} and action in {"directed-objective", "recover-native"}:
            dispatchable.intersection_update({target})
        elif ((objective or {}).get("continuation") or {}).get("kind") == "directed_user_request":
            dispatchable.intersection_update(self.store.coordination_member_ids(snapshot["room"]["id"]))
        if not dispatchable:
            reason = "no_available_partner"
        if action not in {"recover-native", "directed-objective"} and any(member["identity_uncertain"] for member in snapshot["members"] if member["id"] in dispatchable):
            reason = "session_identity_unknown"
        if reason is not None and dispatchable and self._generic_restart_available(snapshot):
            # Whatever refused the usual way on: an idle stopped room can always
            # abandon its ended calls and start again with the facts.
            action, reason = "recover-native", None
        project = snapshot.get("project") or {}
        if (action != "message" and reason != "room_archived" and snapshot["room"]["mode"] == "native_project"
                and project.get("available") is not True):
            # Every way on starts from the shared copy. While it cannot be read (moved, removed, permissions
            # changed) none can start; the page says which, and what the user writes is kept for when it is back.
            reason = project.get("error") or "project_unavailable"
        return {"can_send": reason is None, "reason": reason, "binding": binding, "action": action}

    def _generic_restart_available(self, snapshot):
        """Whether the last-resort restart can start now; judged once per snapshot."""
        if "generic_restart_available" not in snapshot:
            objective, team = snapshot.get("objective") or {}, snapshot.get("team") or {}
            room_id = snapshot["room"]["id"]
            # A copy of the workers: a display read may run on a thread (see _display_read).
            idle = not (room_id in self._captures or any(room == room_id and not worker.done()
                                                         for (room, _), worker in list(self._workers.items())))
            available = (idle and snapshot["room"]["mode"] == "native_project" and snapshot["room"]["lifecycle_state"] == "active"
                         and objective.get("status") in {"stopped", "interrupted"}
                         and team.get("phase") in {"stopped", "unknown", "interrupted", "cancelled"}
                         and not any(item["status"] in {"queued", "working"} for item in snapshot["jobs"] + snapshot["executions"])
                         and self.store.native_recovery_requirements(room_id, generic=True)["unconfirmed_restart"] is not None)
            snapshot["generic_restart_available"] = bool(available)
        return snapshot["generic_restart_available"]

    def _directed_native_recovery_reason(self, snapshot):
        reason = snapshot["current_run"].get("native_recovery_reason")
        if reason in {"agent_quota_unconfirmed", "agent_quota_exhausted", "no_available_partner"}:
            # A new addressed scope preserves D; it does not transfer or resume
            # its former task. Receiver selection is not needed. The selected
            # partner's ordinary availability is still checked before dispatch.
            return self.store.native_recovery_reason(snapshot["room"]["id"])
        return reason

    def _recovered_quota_members(self, snapshot):
        if self.partner_manager is None:
            return []
        retired = (snapshot.get("objective") or {}).get("retired_partners", {})
        eligible = {profile["id"] for profile in self.partner_manager.profiles()
                    if profile["enabled"] and profile["lifecycle_state"] == "active"}
        # Not a partner whose own account refused it: reading as available proves nothing about that.
        return [member["id"] for member in snapshot["members"]
                if member["id"] in retired and retired[member["id"]].get("reason") != PARTNER_ACCOUNT_REFUSED
                and not member["identity_uncertain"]
                and member["id"] in eligible
                and self.registry.get(member["id"]) is not None
                and self.registry.get(member["id"]).adapter == member["adapter"]
                and self.partner_manager.get(member["id"])["availability"]["state"] == "available"]

    async def _refresh_active_quota_members(self, room_id):
        if self.partner_manager is None or self._closed:
            return
        snapshot = self.store.snapshot(room_id)
        objective = snapshot.get("objective") or {}
        if (snapshot["room"]["lifecycle_state"] != "active" or snapshot["room"].get("stop_requested")
                or objective.get("status") not in {"running", "checkpoint"}):
            return
        profiles = {profile["id"] for profile in self.partner_manager.profiles()
                    if profile["enabled"] and profile["lifecycle_state"] == "active"}
        candidates = [provider for provider, retired in objective.get("retired_partners", {}).items()
                      if provider in profiles and retired["reason"] in {"agent_quota_exhausted", "subscription_limit_reached"}]
        if candidates:
            if self.invoke is None:
                await self.partner_manager.refresh_availability(candidates)
            self.store.restore_active_quota_members(room_id, self._recovered_quota_members(self.store.snapshot(room_id)))

    def _audit_native_scope_retry(self, snapshot, candidates):
        """Audit a new attempt of the original scope; never reconstruct old commands."""
        if not candidates:
            raise RoomError("native_recovery_binding_changed")
        room_id = snapshot["room"]["id"]
        project = self._project(room_id)
        current, current_digest = project_state(project)
        by_provider = {item["provider"]: item for item in candidates}
        fingerprints = {}
        called = {entry["provider"] for entry in snapshot["native_executions"]}
        for member in _sessions(snapshot):
            state = self.store.native_workspace(room_id, member["id"])
            if state is None:
                if member["id"] in called:
                    raise RoomError("native_recovery_workspace_unavailable")
                continue
            fingerprints[member["id"]] = self.store._native_state_fingerprint(state)
            candidate = by_provider.get(member["id"])
            if candidate:
                binding = candidate["binding"]
                previous = {entry["path"]: entry["sha256"] for entry in state["files"]}
                expected = [{"path": path, "sha256": previous[path]} for path in sorted(candidate["write_paths"]) if path in previous]
                if (binding.get("revision") != current["revision"] or binding.get("digest") != current_digest
                        or state["revision"] != binding["revision"] or state["index_sha256"] != binding.get("index_sha256")
                        or project.index_sha256(binding["revision"]) != binding.get("index_sha256")
                        or sorted(binding.get("files") or [], key=lambda entry: entry["path"]) != expected):
                    raise RoomError("native_recovery_binding_changed")
            if state.get("conflicts"):
                raise RoomError("native_recovery_unpublished_changes")
            job = {"room_id": room_id, "provider": member["id"],
                   "team": {"task_id": candidate["task_id"] if candidate else None}}
            changes = self._audited_native_changes(job, state, candidate["write_paths"] if candidate else [], [])
            # Old scope errors did not retain a rejection D fingerprint. Only
            # clean current trees (plus existing audited held D) prove no drift.
            if changes["blocked"] or changes["files"]:
                raise RoomError("native_recovery_unpublished_changes")
        return {"candidates": candidates, "workspaces": fingerprints}

    def _audit_cut_off_work(self, room_id):
        """Unimported edits a cleanly cut-off work call left in its owner's tree.

        Only edits wholly inside that task's own paths are retained for the
        read-only inspection the next round starts with; the inspection's own
        finish re-checks the same bytes. Anything else is left as it was.
        """
        retained = []
        for candidate in self.store.native_cut_off_work(room_id):
            state = self.store.native_workspace(room_id, candidate["provider"])
            if state is None or state.get("conflicts"):
                continue
            try:
                changes = native_workspace.collect_changes(state["project"], state, candidate["write_paths"], resolved_conflicts=[])
            except (native_workspace.NativeWorkspaceError, OSError):
                continue
            if changes["blocked"] or not changes["files"]:
                continue
            retained.append({**candidate, "observation": self._native_metadata_observation(
                state, changes, candidate["write_paths"], [])})
        return retained

    async def objective_action(self, room_id, action, request_id, *, run_id=None, revision=None, digest=None,
                               execution_policy=None, objective_id=None, text=None, source="user", user_message=None,
                               _request_identity=None, _runtime_update=None, _message_target="all", _message_source="user"):
        self._available()
        if source != "user":
            raise RoomError("user_execution_policy_required")
        if action == "reassess-objective" and any(value is not None for value in (execution_policy, objective_id, text)):
            raise RoomError("invalid_request")
        self._require_active_room(room_id)
        if action != "pause" and _message_source == "user":
            self._user_spoke(room_id, _message_target, "user_continue")
        binding = {"run_id": run_id, "revision": revision, "digest": digest}
        parameters = [objective_id] if action in {"pause", "resume"} else [binding]
        if action == "answer":
            text = _visible(checked_message(text))
            parameters.extend([objective_id, text])
        if user_message is not None:
            user_message = _visible(checked_message(user_message))
        if action in {"objective", "restart-objective", "directed-objective"}:
            from .execution_policy import normalized_policy, ExecutionPolicyError
            try:
                execution_policy = normalized_policy(execution_policy)
            except ExecutionPolicyError:
                raise RoomError("invalid_execution_policy") from None
            if execution_policy is None:
                raise RoomError("invalid_execution_policy")
            parameters.append(execution_policy)
        if self._continuation_seen(room_id, action, request_id, parameters, _request_identity):
            return self._snapshot(room_id)
        async with self._run_controls.setdefault(room_id, asyncio.Lock()):
            if self._continuation_seen(room_id, action, request_id, parameters, _request_identity):
                return self._snapshot(room_id)
            snapshot = self._snapshot(room_id)
            if action not in {"pause", "resume"}:
                current = self._expected_run(snapshot, run_id, revision, digest)
                if action == "objective" and not current["can_start_objective"]:
                    raise RoomError("objective_unavailable")
                if action == "restart-objective" and not current["can_restart_objective"]:
                    raise RoomError(current["restart_objective_reason"])
                if action == "directed-objective":
                    reason = self.store.directed_objective_reason(room_id, _message_target)
                    if reason:
                        raise RoomError(reason)
                if action == "continue" and not ((snapshot.get("objective") or {}).get("next_step") or {}).get("can_start"):
                    raise RoomError("objective_continue_unavailable")
                if action == "answer" and not (snapshot.get("objective") or {}).get("can_answer"):
                    raise RoomError("objective_answer_unavailable")
                if action == "reassess-objective" and not current["can_reassess_objective"]:
                    raise RoomError(current["reassess_objective_reason"])
                if action == "followup-objective" and not current["can_reassess_objective"]:
                    if (current["reassess_objective_reason"] != "agent_quota_exhausted"
                            or not self._recovered_quota_members(snapshot)):
                        raise RoomError(current["reassess_objective_reason"])
            # Resuming a paused wait only returns to the wait; it dispatches nothing.
            reached = []
            resumes_wait = action == "resume" and self.store.paused_resume_status(room_id) in {"stopped", "interrupted", "needs_user"}
            if action in {"objective", "restart-objective", "directed-objective", "continue", "resume", "answer", "reassess-objective", "followup-objective"} \
                    and not resumes_wait:
                policy = execution_policy or (snapshot.get("objective") or {}).get("execution_policy")
                retired = {} if action in {"restart-objective", "followup-objective"} else (snapshot.get("objective") or {}).get("retired_partners", {})
                dispatchable = set(self.store.dispatchable_member_ids(room_id))
                everyone = [item["id"] for item in snapshot["members"] if item["id"] in dispatchable
                            and (action != "directed-objective" or item["id"] == _message_target)]
                try:
                    quota_blocked = await self._guard_continue_availability(
                        [member for member in everyone if _request_identity is not None or member not in retired], policy, True)
                except RoomError as error:
                    reached = self._user_word_reaches(error, everyone)
                    if not reached:
                        raise
                    quota_blocked = await self._guard_continue_availability(reached, policy, True)
            else:
                quota_blocked = []
            runtime_change = None
            if _runtime_update:
                snapshot = self._snapshot(room_id)
                self._expected_run(snapshot, **binding)
                runtime_change = self._checked_runtime_change(snapshot, **_runtime_update)
            baseline = None
            if action in {"objective", "restart-objective", "directed-objective"}:
                project = snapshot.get("project") or {}
                actual = {file["path"]: file for file in project.get("files", [])}
                review_retry = (action == "restart-objective"
                    and (self.store.host_text_failure(room_id) or {}).get("review_only") is True)
                changed = []
                if action == "restart-objective" and not review_retry:
                    files, changed = self.store.restart_result_files(room_id, run_id,
                        {path: file["sha256"] for path, file in actual.items()})
                else:
                    files = self.store.run_result_files(room_id, run_id, include_provenance=True,
                                                        include_retry_review=review_retry)
                    if any(actual.get(file["path"], {}).get("sha256") != file["sha256"] for file in files):
                        raise RoomError("objective_binding_changed")
                baseline = {"run_id": run_id, "revision": revision, "digest": digest, "files": files, "verified": True}
                if changed:
                    baseline["changed_since_delivery"] = changed
                if review_retry:
                    baseline["review_retry"] = True
            elif action == "followup-objective":
                delivery = snapshot["objective"]["delivery"]
                # A file changed after its delivery was recorded (work accepted
                # through a later review task, a partner's last commit) is the
                # room's current state, not a reason to refuse what the user says
                # next: 九烛 could take no message at all once its goal completed.
                # The baseline keeps the files that still match and names the rest.
                baseline = {"run_id": run_id, "revision": revision, "digest": digest,
                            "files": [file for file in delivery["files"] if file["verified"] or file.get("reworking")],
                            "verified": True}
                if not delivery["verified"]:
                    baseline["changed_since_delivery"] = delivery["missing_or_changed"]
            scope_retry = None
            if (action == "restart-objective" and snapshot["room"]["mode"] == "native_project"
                    and any(task["status"] == "blocked" and task["blocked_reason"] == "team_scope_conflict"
                            for task in snapshot["team"]["tasks"])):
                scope_retry = self._audit_native_scope_retry(snapshot, self.store.native_scope_retry_candidates(room_id))
            retained_work = (self._audit_cut_off_work(room_id)
                             if action == "restart-objective" and snapshot["room"]["mode"] == "native_project" else None)
            self.store.objective_action(room_id, action, request_id, parameters, binding=binding,
                                        policy=execution_policy, objective_id=objective_id, baseline=baseline, answer=text,
                                        user_message=user_message, request_identity=_request_identity,
                                        quota_recovered=(self._quota_recovered(snapshot, reached) if _request_identity is not None
                                                         else [member for member in reached if member in retired]),
                                        runtime_change=runtime_change, message_target=_message_target, scope_retry=scope_retry,
                                        retained_work=retained_work, waiting=action == "pause" and snapshot.get("stop_kind") in {"auto", "quota_wait"},
                                        message_source=_message_source)
            for member in quota_blocked:
                self._retire_quota(room_id, member, "agent_quota_exhausted")
            self._wake(room_id)
            return self._snapshot(room_id)

    def _quota_recovered(self, snapshot, reached):
        """Partners back in the run: those whose quota reads as back, and those
        the user's word reached although theirs does not."""
        retired = (snapshot.get("objective") or {}).get("retired_partners") or {}
        return sorted(set(self._recovered_quota_members(snapshot)) | {member for member in reached if member in retired})

    def _continuation_seen(self, room_id, action, request_id, parameters, identity):
        if identity is not None:
            return self.store.natural_message_seen(room_id, request_id, identity)
        return self.store.objective_action_seen(room_id, action, request_id, parameters)

    def _advance_objective(self, room_id):
        """Advance once at a known cleanup boundary, after sandbox scheduling."""
        if not self.store.snapshot(room_id, events=False).get("objective"):
            return
        if self.store.pending_withdrawal_restores(room_id):
            return  # withdrawn bytes are still in the shared project; never assess or deliver them
        snapshot = self._snapshot(room_id)
        objective = snapshot.get("objective")
        if not objective or objective["status"] in {"paused", "stopped", "interrupted", "complete", "needs_user"}:
            return
        if any(job["status"] in {"queued", "working"} for job in snapshot["jobs"]):
            return
        if any(run["status"] in {"queued", "working"} for run in snapshot["executions"]):
            return
        if self._team_cleanup_unknown(snapshot):
            return
        if not self.store.stage_cleanup_confirmed(room_id):
            return
        current = snapshot["current_run"]
        binding = {"run_id": current["id"], "revision": current["revision"], "digest": current["digest"]}
        if objective["status"] == "running" and any(task["status"] == "blocked" for task in snapshot["team"]["tasks"]):
            self.store.require_task_decision(room_id, binding)
            return
        if read_only(snapshot["room"]["work_mode"], snapshot["room"].get("runtime_settings")):
            # Discussion finishes without claiming implementation completion or
            # starting another autonomous assessment/implementation stage. Left
            # running, the room looked busy forever: it offered 暂停推进, was
            # listed as in progress, and a restart treated it as interrupted.
            if objective["status"] == "running" and snapshot["team"]["phase"] == "ready_for_user":
                self.store.finish_read_only_objective(room_id, binding)
            return
        if objective["status"] == "running" and snapshot["team"]["phase"] == "ready_for_user":
            if (snapshot["room"]["mode"] == "python_sandbox"
                    and not read_only(snapshot["room"]["work_mode"], snapshot["room"].get("runtime_settings"))
                    and snapshot["collaboration"]["outcome"]["validation"]["scope"] != "sandbox_execution"):
                return
            if snapshot["room"]["mode"] == "native_project" and self._tidy_before_checkpoint(room_id):
                return
            self.store.begin_objective_checkpoint(room_id, binding)
        elif objective["status"] == "awaiting_continue":
            if not objective["next_step"]["can_start"]:
                self.store.stop_objective_limit(room_id)
                return
            if objective["mode"] == "autonomous":
                self.store.objective_action(room_id, "continue", "automatic-" + objective["id"] + "-" + current["id"],
                                            [binding], binding=binding)

    def _source_plan(self, snapshot):
        """Bind only an immediately preceding frozen plan, never ambient chat."""
        current = snapshot.get("current_run")
        if not current or current["work_mode"] != "build" or len(snapshot["runs"]) < 2:
            return None
        previous = snapshot["runs"][-2]
        if previous["work_mode"] != "plan":
            return None
        archived = self.store.read_run(snapshot["room"]["id"], previous["id"])
        tasks = archived["team"]["tasks"]
        # The 24 KiB shared result budget leaves space for current project
        # observations. Each peer receives the same bounded frozen material.
        per_task = (24 * 1024) // max(1, len(tasks))
        results = [{key: task[key] for key in ("id", "title", "status", "result_version", "result_digest", "reviewer")}
                   | {"result": _byte_excerpt(task.get("result") or "", per_task),
                      "result_sha256": hashlib.sha256((task.get("result") or "").encode("utf-8")).hexdigest()}
                   for task in tasks]
        goal = _byte_excerpt(previous["goal"], 4096)
        return {"source": "coordinator_frozen_run", "run_id": previous["id"],
                "revision": previous["revision"], "digest": previous["digest"], "goal": goal,
                "tasks": results, "truncated": goal["truncated"] or any(item["result"]["truncated"] for item in results),
                "result_byte_limit": 24 * 1024,
                "scope": "delivered_task_results_only_not_complete_discussion"}

    def _available(self):
        if self._closed:
            raise RoomError("service_stopping")
        self._resume_lifecycle_operations()
        self._resume_project_deletions()
        self._resume_partner_operations()

    async def status(self):
        self._available()
        self._sync_partners()
        execution = await self._execution_ready()
        return {"app": "local-agent-rooms", "capabilities": {"text_only": True, "tools": False, "execution_policy": True, "continuous_objective": True, "native_project": True, "natural_continuation": True, "natural_runtime_settings": True, "room_lifecycle_operations": True, "room_native_session_cleanup": True, "message_receipts": True, "project_registration_deletion": True, "partner_lifecycle_operations": True, "room_paging_v1": True, "user_outbox_v1": True, "room_media_v1": True, "room_code_status_v1": True, "room_member_invitation_v1": True, "task_withdrawal_v1": True, "task_answer_v1": True, "task_answer_options_v1": True},
                "user_outbox_scope": self.user_outbox_scope,
                "transport_limits": room_projection.transport_limits(),
                "autonomous_work_active": self.store.autonomous_work_active(),
                "work_modes": list(WORK_MODES),
                "task_modes": ["text", "text_artifacts", "python_artifacts", "project_folder", "project_files", "native_project"] + (["python_sandbox"] if execution["available"] else []),
                "sandbox_execution": execution,
                "providers": list(self.store.agents),
                "agents": [spec for spec in self.registry.describe() if spec["id"] in self.store.agents], "usage": None,
                "bean_styles": bean_styles(),
                "background_error": self._background_error,
                "limits": {"calls_per_room": None, "room_seconds": None,
                           "call_seconds": None,
                           "team_calls_per_room": None, "team_room_seconds": None}}

    async def create_room(self, goal, target, request_id, *, source="user", mode="text",
                          participants=None, project_id=None, collaboration=False, work_mode=None, runtime_settings=None, execution_policy=None):
        return await self._create_room(goal, target, request_id, source=source, mode=mode,
                                       participants=participants, project_id=project_id, collaboration=collaboration, work_mode=work_mode, runtime_settings=runtime_settings, execution_policy=execution_policy)

    async def native_handoff(self, room_id, request_id, *, run_id, revision, digest, execution_policy, runtime_settings, source="user"):
        """Explicitly create a native continuation; never mutate the old ledger."""
        if source != "user":
            raise RoomError("user_native_permission_required")
        self._available()
        from .execution_policy import normalized_policy, ExecutionPolicyError
        try:
            policy = normalized_policy(execution_policy)
        except ExecutionPolicyError:
            raise RoomError("invalid_execution_policy") from None
        if policy is None:
            raise RoomError("invalid_execution_policy")
        binding = {"run_id": run_id, "revision": revision, "digest": digest}
        parameters = [binding, policy, runtime_settings]
        prior = self.store.native_handoff_request(room_id, request_id, parameters)
        if prior:
            return self._snapshot(prior)
        async with self._run_controls.setdefault(room_id, asyncio.Lock()):
            prior = self.store.native_handoff_request(room_id, request_id, parameters)
            if prior:
                return self._snapshot(prior)
            snapshot = self._snapshot(room_id)
            current = self._expected_run(snapshot, run_id, revision, digest)
            if not current["can_native_handoff"]:
                raise RoomError(current["native_handoff_reason"])
            members = [member["id"] for member in snapshot["members"]]
            self._checked_runtime_settings(runtime_settings, members, "build")
            goal = (snapshot.get("objective") or {}).get("original_goal") or snapshot["room"]["goal"]
            self.store.mark_outbox_preparation(request_id)
            new = await self._create_room(goal, snapshot["team"]["plan_author"],
                "native-room-" + hashlib.sha256(request_id.encode()).hexdigest(), mode="native_project",
                participants=members, project_id=snapshot["room"]["project_id"], collaboration=True,
                work_mode="build", runtime_settings=runtime_settings, execution_policy=policy, defer_start=True)
            new_id = new["room"]["id"]
            if new["room"]["status"] != "running" or new["budget"]["used"] != 0:
                raise RoomError("native_handoff_unconfirmed")
            stop = threading.Event()
            operation = asyncio.create_task(asyncio.to_thread(self._bootstrap_native_handoff, new_id, room_id, revision, stop.is_set))
            try:
                prepared = await asyncio.shield(operation)
                self._expected_run(self._snapshot(room_id), run_id, revision, digest)
                files = self.store.run_result_files(room_id, run_id, include_provenance=True)
                baseline = {"source_room_id": room_id, **binding, "files": files, "verified": True}
                self.store.carry_native_handoff(new_id, room_id, binding, request_id, parameters, baseline, prepared)
            except BaseException as error:
                stop.set()
                try:
                    await asyncio.shield(operation)
                except Exception:
                    pass
                self.store.request_stop(new_id, "native_handoff_unconfirmed")
                self.store.finish_stop(new_id, confirmed=True, final_status="failed")
                if isinstance(error, native_workspace.NativeWorkspaceError):
                    raise RoomError("native_handoff_unconfirmed") from None
                raise
            self._wake(new_id)
            return self._snapshot(new_id)

    async def recover_native(self, room_id, request_id, *, run_id, revision, digest, user_message=None, source="user", _request_identity=None, _runtime_update=None,
                             _message_target="all"):
        """A user-authorized fresh-session attempt, never a replay of an unknown call."""
        if source != "user":
            raise RoomError("user_native_permission_required")
        options = dict(run_id=run_id, revision=revision, digest=digest, user_message=user_message, source=source,
                       _request_identity=_request_identity, _runtime_update=_runtime_update, _message_target=_message_target)
        self._user_spoke(room_id, _message_target, "user_continue")
        with self._one_action(room_id):
            try:
                return await self._recover_native(room_id, request_id, **options)
            except RoomError as error:
                # A specific recovery that turned out not to hold (its evidence
                # moved, its audit refused) never leaves the room stopped: the
                # ended calls are abandoned instead and nothing from them is used.
                if not (error.code.startswith("native_recovery_") or error.code in _GENERIC_RESTART_AFTER):
                    raise
                return await self._recover_native(room_id, request_id, **options, _generic=True)

    async def _recover_native(self, room_id, request_id, *, run_id, revision, digest, user_message=None, source="user",
                              _request_identity=None, _runtime_update=None, _message_target="all", _generic=False):
        self._available()
        if user_message is not None:
            user_message = _visible(checked_message(user_message))
        binding = {"run_id": run_id, "revision": revision, "digest": digest}
        parameters = [binding] + ([user_message] if user_message is not None else [])
        if self._continuation_seen(room_id, "recover-native", request_id, parameters, _request_identity):
            return self._snapshot(room_id)
        async with self._run_controls.setdefault(room_id, asyncio.Lock()):
            if self._continuation_seen(room_id, "recover-native", request_id, parameters, _request_identity):
                return self._snapshot(room_id)
            snapshot = self._snapshot(room_id)
            project = snapshot.get("project") or {}
            if snapshot["room"]["mode"] == "native_project" and project.get("available") is not True:
                # The shared copy cannot be read (moved, removed, or its permissions changed): nothing can be
                # compared with it, so say which, instead of failing on the file list that is not there.
                raise RoomError(project.get("error") or "project_unavailable")
            current = self._expected_run(snapshot, run_id, revision, digest)
            directed_followup = (user_message is not None and _message_target not in {"all", "both"}
                and snapshot["team"]["phase"] in {"stopped", "unknown", "interrupted"})
            reason = self._directed_native_recovery_reason(snapshot) if directed_followup else current["native_recovery_reason"]
            generic = False
            if reason or _generic:
                # Only the user's own continue, or the host pressing it for
                # them, abandons calls. The host's quota handoff never does.
                if source != "user" or not self._generic_restart_available(snapshot):
                    raise RoomError(reason or "native_recovery_unavailable")
                generic, directed_followup = True, False
            quota_failure = None if generic else current.get("native_quota_failure")
            quota_returned = []
            if quota_failure and self._quota_source_back(snapshot, quota_failure["provider"], quota_failure["source_job_id"]):
                quota_returned, quota_failure = [quota_failure["provider"]], None
            retired = (snapshot.get("objective") or {}).get("retired_partners") or {}
            # The run this recovery starts keeps an out-of-quota partner out, unless its quota
            # is known to be back: the partner directory says so, or, with no directory, the
            # availability check now lets it through.
            out_of_quota = [provider for provider, entry in retired.items() if partner_of(provider) == provider
                            and entry.get("reason") in {"agent_quota_exhausted", "subscription_limit_reached"}]
            if self.partner_manager is not None:
                if out_of_quota and self.invoke is None:
                    # What the directory holds may predate a reset: the app was closed, or
                    # nothing has asked since the partner left. Ask now, so a partner whose
                    # quota is back is in this run from its first task, not put back after
                    # the first call ends and the tasks are already handed out.
                    await self.partner_manager.refresh_availability(out_of_quota)
                quota_back = sorted(set(self._recovered_quota_members(snapshot)) | set(quota_returned or ()))
                # Partners the user's own continue just released come back too,
                # unless their usage, read a moment ago, still says spent.
                lifted = self._user_lifted.pop(room_id, set())
                quota_back = sorted(set(quota_back) | {provider for provider in out_of_quota if provider in lifted
                    and (self._user_named.get(provider, 0) > time.monotonic()
                         or self.partner_manager.get(provider)["availability"]["state"] != "blocked")})
            else:
                quota_back = []
                for provider in out_of_quota:
                    try:
                        await self._guard_availability([provider])
                    except RoomError:
                        continue
                    quota_back.append(provider)
            # An exact exhausted source is being retired, not checked as a
            # possible recipient. Its login cache cannot veto healthy receivers.
            # Partners still retired from this objective receive no work; an
            # unreadable login for one of them cannot veto the remaining peers.
            # One whose quota is back counts: when every partner had run out,
            # it is the only one who can take the work.
            everyone = ([_message_target] if directed_followup else
                        [member["id"] for member in snapshot["members"]
                         if not quota_failure or member["id"] != quota_failure["provider"]])
            try:
                quota_blocked = await self._guard_continue_availability(
                    [member for member in everyone if member not in retired or member in quota_back],
                    snapshot["objective"]["execution_policy"], source == "user")
            except RoomError as error:
                # Nobody reads as able to work. The user's own continue still goes out.
                reached = self._user_word_reaches(error, everyone) if source == "user" else []
                if not reached:
                    raise
                quota_back = sorted(set(quota_back) | {provider for provider in out_of_quota if provider in reached})
                quota_blocked = await self._guard_continue_availability(
                    [member for member in everyone if member not in retired or member in quota_back],
                    snapshot["objective"]["execution_policy"], True)
            if quota_failure:
                quota_blocked = sorted(set(quota_blocked) | {quota_failure["provider"]})
            if source != "user" or _BY_HOST.get():
                # A partner whose own account refused it neither looks at the scene its call left
                # nor takes retained work: the host's own continue does not try it again.
                quota_blocked = sorted(set(quota_blocked) | {provider for provider, entry in retired.items()
                                                             if entry.get("reason") == PARTNER_ACCOUNT_REFUSED})
            runtime_change = None
            if _runtime_update:
                snapshot = self._snapshot(room_id)
                self._expected_run(snapshot, **binding)
                runtime_change = self._checked_runtime_change(snapshot, **_runtime_update)
            receivers = ({} if directed_followup or generic else self._partial_recovery_receivers(snapshot, blocked=quota_blocked))
            if not generic and self.store.native_partial_recovery_candidates(room_id) and receivers is None:
                raise RoomError("agent_quota_exhausted")
            help_candidate = None if generic else self.store.native_help_repair_candidate(room_id)
            if help_candidate:
                help_repair = self._audit_native_help_repair(snapshot, help_candidate)
                if any(file["owner"] in quota_blocked for file in help_repair["metadata"]["files"]):
                    raise RoomError("agent_quota_exhausted")
                audit_digest = hashlib.sha256(json.dumps(help_repair, sort_keys=True).encode()).hexdigest()
                legacy_attestation, metadata_correction, partial_works = None, None, []
            else:
                help_repair = None
            operation = (None if help_repair else
                         asyncio.create_task(asyncio.to_thread(self._audit_native_recovery, snapshot, receivers,
                                                               fresh_quota=True, generic=generic)))
            try:
                if operation:
                    await asyncio.wait({operation})
                    audit_digest, legacy_attestation, metadata_correction, partial_works = operation.result()
            except asyncio.CancelledError:
                while not operation.done():
                    try:
                        await asyncio.wait({operation})
                    except asyncio.CancelledError:
                        continue
                try:
                    operation.result()
                except Exception:
                    pass
                raise
            if metadata_correction and metadata_correction["candidate"]["provider"] in quota_blocked:
                raise RoomError("agent_quota_exhausted")
            self._expected_run(self._snapshot(room_id), run_id, revision, digest)
            actual = {file["path"]: file for file in snapshot["project"]["files"]}
            files = self.store.run_result_files(room_id, run_id, include_provenance=True)
            if generic:
                # The new run starts from the shared files as they are now.
                files = [file for file in files if actual.get(file["path"], {}).get("sha256") == file["sha256"]]
            if any(actual.get(file["path"], {}).get("sha256") != file["sha256"] for file in files):
                raise RoomError("native_recovery_binding_changed")
            baseline = {**binding, "files": files, "verified": True}
            receiver_workspaces = {}
            try:
                if help_repair and not directed_followup:
                    self.store.mark_outbox_preparation(request_id)
                    preparation = asyncio.create_task(asyncio.to_thread(self._prepare_native_help_repairs, snapshot, help_repair))
                    try:
                        await asyncio.wait({preparation})
                        receiver_workspaces = preparation.result()
                    except asyncio.CancelledError:
                        while not preparation.done():
                            try:
                                await asyncio.wait({preparation})
                            except asyncio.CancelledError:
                                continue
                        try:
                            for provider, prepared in preparation.result().items():
                                self._discard_partial_receiver(room_id, provider, prepared)
                            self._discard_help_repair_roots(preparation.result())
                        except Exception:
                            pass
                        raise
                for partial in ([] if directed_followup else partial_works):
                    if partial["receiver"] == partial["candidate"]["provider"]:
                        continue
                    self.store.mark_outbox_preparation(request_id)
                    preparation = asyncio.create_task(asyncio.to_thread(self._prepare_partial_receiver, snapshot, partial))
                    try:
                        await asyncio.wait({preparation})
                        receiver_workspaces[partial["receiver"]] = preparation.result()
                    except asyncio.CancelledError:
                        while not preparation.done():
                            try:
                                await asyncio.wait({preparation})
                            except asyncio.CancelledError:
                                continue
                        try:
                            self._discard_partial_receiver(room_id, partial["receiver"], preparation.result())
                        except Exception:
                            pass
                        raise
            except BaseException:
                for provider, prepared in receiver_workspaces.items():
                    self._discard_partial_receiver(room_id, provider, prepared)
                if help_repair:
                    self._discard_help_repair_roots(receiver_workspaces)
                raise
            try:
                self._expected_run(self._snapshot(room_id), run_id, revision, digest)
                paths = sorted({path for task in snapshot["team"]["tasks"] for path in task["write_paths"]}
                               | {path for partial in partial_works for path in partial["candidate"]["write_paths"]})
                ownership_files = []
                for offset in range(0, len(paths), 16):
                    ownership_files.extend(self._project(room_id).metadata_for_paths(paths[offset:offset + 16]))
                for retained in partial_works:
                    if (retained["candidate"].get("requires_quota_failure_audit")
                            and self._audit_native_quota_failure(snapshot, retained["candidate"], fresh=True) != retained["quota_failure_receipt"]):
                        raise RoomError("native_recovery_diagnostic_unconfirmed")
                self.store.recover_native(room_id, request_id, binding, baseline=baseline, audit_digest=audit_digest,
                                          legacy_attestation=legacy_attestation, metadata_correction=metadata_correction,
                                          partial_works=partial_works, receiver_workspaces=receiver_workspaces,
                                          help_repair=help_repair,
                                          quota_blocked=quota_blocked, ownership_files=ownership_files, user_message=user_message,
                                          request_identity=_request_identity, runtime_change=runtime_change, message_target=_message_target,
                                          directed_followup=directed_followup, recovery_source=source, generic=generic,
                                          quota_returned=quota_returned, quota_back=quota_back)
            except BaseException:
                for provider, prepared in receiver_workspaces.items():
                    self._discard_partial_receiver(room_id, provider, prepared)
                if help_repair:
                    self._discard_help_repair_roots(receiver_workspaces)
                raise
            for member in quota_blocked:
                self._retire_quota(room_id, member, "agent_quota_exhausted")
            self._wake(room_id)
            return self._snapshot(room_id)

    @staticmethod
    def _discard_help_repair_roots(workspaces):
        # Individual uninstalled project trees have already been removed.
        # rmdir only removes their now-empty operation root, never another D.
        for workspace in workspaces.values():
            try:
                Path(workspace["project"]).parent.parent.rmdir()
            except OSError:
                pass

    def _audit_native_help_repair(self, snapshot, candidate):
        """Freeze a failed helper's existing-file proposals, never import them."""
        room_id = snapshot["room"]["id"]
        project = self._project(room_id)
        (actual, actual_digest), binding = project_state(project), candidate["binding"]
        state = self.store.native_workspace(room_id, candidate["provider"])
        if (state is None or type(binding.get("revision")) is not int
                or actual["revision"] != binding["revision"] or actual_digest != binding.get("digest")
                or state["revision"] != binding["revision"] or state["index_sha256"] != binding.get("index_sha256")
                or project.index_sha256(binding["revision"]) != binding.get("index_sha256") or state.get("conflicts")):
            raise RoomError("native_recovery_binding_changed")
        baseline = {file["path"]: file["sha256"] for file in state["files"]}
        if sorted(binding.get("files", []), key=lambda file: file["path"]) != sorted(
                [{"path": path, "sha256": baseline[path]} for path in candidate["write_paths"] if path in baseline],
                key=lambda file: file["path"]):
            raise RoomError("native_recovery_binding_changed")
        changes = native_workspace.collect_changes(state["project"], state, list(baseline), resolved_conflicts=[])
        if changes["blocked"] or not changes["files"]:
            raise RoomError("native_recovery_unpublished_changes")
        paths = [file["path"] for file in changes["files"]]
        metadata = [file for offset in range(0, len(paths), 16)
                    for file in project.metadata_for_paths(paths[offset:offset + 16])]
        members = {member["id"] for member in snapshot["members"]}
        if ({file["path"] for file in metadata} != set(paths)
                or any(file["owner"] not in members or baseline[file["path"]] != file["sha256"]
                       for file in metadata) or set(paths).intersection(candidate["write_paths"])):
            raise RoomError("team_scope_conflict")
        # Another private tree cannot be replaced merely because a helper
        # proposed a repair owned by that provider.
        called = {entry["provider"] for entry in snapshot["native_executions"]}
        for member in _sessions(snapshot):
            if member["id"] == candidate["provider"]:
                continue
            other = self.store.native_workspace(room_id, member["id"])
            if other is None:
                if member["id"] in called:
                    raise RoomError("native_recovery_workspace_unavailable")
                continue
            archive = other.get("partial_archive")
            other_changes = native_workspace.collect_changes(other["project"], other, archive["paths"] if archive else [], resolved_conflicts=[])
            if (other.get("conflicts") or other_changes["blocked"] or other_changes["files"] and not archive
                    or archive and self._native_metadata_observation(other, other_changes, archive["paths"], [])["files"] != archive["observation"]["files"]):
                raise RoomError("native_recovery_unpublished_changes")
        if native_workspace.collect_changes(state["project"], state, list(baseline), resolved_conflicts=[]) != changes:
            raise RoomError("native_recovery_unpublished_changes")
        return {"candidate": candidate, "metadata": {"revision": actual["revision"], "digest": _project_digest(actual), "files": metadata},
                "observation": self._native_metadata_observation(state, changes, paths, []),
                "source_project": state["project"], "historical_immutability_unconfirmed": True,
                "external_effects_unconfirmed": True}

    def _prepare_native_help_repairs(self, snapshot, repair):
        room_id, candidate = snapshot["room"]["id"], repair["candidate"]
        if self._audit_native_help_repair(snapshot, candidate) != repair:
            raise RoomError("native_recovery_unpublished_changes")
        state = self.store.native_workspace(room_id, candidate["provider"])
        paths = [file["path"] for file in repair["metadata"]["files"]]
        changes = native_workspace.collect_changes(state["project"], state, paths, resolved_conflicts=[])
        prepared = {}
        root = self.workspace.parent / "native-transfers" / room_id / str(uuid4())
        root.mkdir(parents=True, mode=0o700)
        export = root / "canonical"
        try:
            manifest = self._project(room_id).materialize_snapshot(export, candidate["binding"]["revision"])
            for provider in sorted({file["owner"] for file in repair["metadata"]["files"]}):
                selected = {file["path"] for file in repair["metadata"]["files"] if file["owner"] == provider}
                destination = root / provider / "project"
                destination.parent.mkdir(mode=0o700)
                workspace = native_workspace.prepare_retained_workspace(destination, export, manifest, state["project"],
                    [file for file in changes["files"] if file["path"] in selected], baseline_packs=self._baseline_packs(room_id))
                workspace.update(revision=manifest["revision"], index_sha256=manifest["index_sha256"], blocked=[])
                observed = native_workspace.collect_changes(workspace["project"], workspace, sorted(selected), resolved_conflicts=[])
                expected = [file for file in repair["observation"]["files"] if file["path"] in selected]
                if observed["blocked"] or self._native_metadata_observation(workspace, observed, sorted(selected), [])["files"] != expected:
                    raise RoomError("native_recovery_unpublished_changes")
                prepared[provider] = workspace
            if self._audit_native_help_repair(snapshot, candidate) != repair:
                raise RoomError("native_recovery_unpublished_changes")
            return prepared
        except BaseException:
            import shutil
            shutil.rmtree(root)
            raise
        finally:
            import shutil
            if export.exists():
                shutil.rmtree(export)

    @staticmethod
    def _handoff_order(choices, team):
        """Who should take over a partner's work, best first; ties keep the given order."""
        held = {member: sum(item.get("owner") == member and not task_settled(item) for item in team["tasks"])
                for member in choices}
        builds = {item["id"]: item.get("takes_build_work", True) for item in team["members"]}
        return sorted(choices, key=lambda member: (not builds.get(member, True), held[member]))

    def _partial_recovery_receivers(self, snapshot, *, blocked=None):
        candidates = self.store.native_partial_recovery_candidates(snapshot["room"]["id"])
        receivers = {}
        used = set()
        quota_failure = (snapshot.get("current_run") or {}).get("native_quota_failure")
        blocked = set(blocked or []) | ({quota_failure["provider"]} if quota_failure and not self._quota_source_back(
            snapshot, quota_failure["provider"], quota_failure["source_job_id"]) else set())
        # Reserve available original owners before assigning a quota fallback;
        # one owner's retained tree must never replace another owner's D.
        def available(provider):
            spec = self.registry.get(provider)
            member = next(item for item in _sessions(snapshot) if item["id"] == provider)
            # Match ordinary dispatch: unknown is usable when selectable, not
            # a positive balance. A retained identity-bound block stays closed.
            return (spec is not None and spec.adapter in NATIVE_IDS and spec.adapter == member["adapter"]
                    and provider not in (blocked or []) and not self._held_by_reading(provider))
        for candidate in candidates:
            if available(candidate["provider"]):
                receivers[candidate["job_id"]] = candidate["provider"]
                used.add(candidate["provider"])
        for candidate in candidates:
            task = next((item for item in snapshot["team"]["tasks"] if item["id"] == candidate["task_id"]), None)
            if (candidate.get("capability") if task is None else task["capability"]) not in {"text", "python"}:
                return None
            if candidate["job_id"] in receivers:
                continue
            choices = [member["id"] for member in snapshot["members"] if member["id"] not in used and available(member["id"])]
            if not snapshot["objective"]["execution_policy"]["quota_failover"] or not choices:
                return None
            # Whoever holds least takes it over; a member the team keeps back (low quota, past the user's
            # ceiling, a role that does not build) only when nobody else can.
            choices = self._handoff_order(choices, snapshot["team"])
            receivers[candidate["job_id"]] = choices[0]
            used.add(choices[0])
        return receivers

    def _quota_source_back(self, snapshot, provider, job_id):
        """The partner whose quota stopped a call takes its own task back once
        its quota has positively returned; until then only a peer can. Usage
        read before that call failed proves nothing about now."""
        if self.partner_manager is None:
            return False
        events = snapshot.get("events")
        if events is None:  # The watchdog's snapshot carries no timeline.
            events = self.store.job_events(snapshot["room"]["id"], job_id, ("job_finished",))
        failed_at = max((event["created_at"] for event in events
                         if event["kind"] == "job_finished" and event.get("job_id") == job_id), default=None)
        try:
            checked = ((self.partner_manager.get(provider).get("account") or {}).get("quota") or {}).get("checked_at")
        except PartnerError:
            return False
        return (failed_at is not None and type(checked) in (int, float) and checked > failed_at
                and self._quota_returned([provider], {provider: failed_at}))

    def _partial_recovery_receiver(self, snapshot, *, blocked=None):
        receivers = self._partial_recovery_receivers(snapshot, blocked=blocked)
        return next(iter(receivers.values()), None) if receivers is not None else None

    def _partial_recovery_unavailable_reason(self, snapshot):
        if self.partner_manager is not None:
            profiles = {profile["id"]: profile for profile in self.partner_manager.profiles()
                        if profile["enabled"] and profile["lifecycle_state"] == "active"}
            # The partner whose call just ran out of quota is not a receiver to wait on.
            quota_failure = (snapshot.get("current_run") or {}).get("native_quota_failure")
            source = quota_failure["provider"] if quota_failure else None
            states = [profiles[member["id"]]["availability"] for member in snapshot["members"]
                      if member["id"] in profiles and member["id"] != source]
            if not states:
                return "no_available_partner"
            if any(item["state"] != "blocked" or item.get("reason") == "account_identity_unknown" for item in states):
                return "agent_quota_unconfirmed"
        return "agent_quota_exhausted"

    def _prepare_partial_receiver(self, snapshot, partial):
        room_id, source = snapshot["room"]["id"], partial["candidate"]
        state = self.store.native_workspace(room_id, source["provider"])
        changes = native_workspace.collect_changes(state["project"], state, source["write_paths"], resolved_conflicts=[])
        observed = self._audit_native_metadata_candidate(snapshot, source, state, changes)
        if observed["files"] != partial["observation"]["files"]:
            raise RoomError("native_recovery_unpublished_changes")
        root = self.workspace.parent / "native-transfers" / room_id / str(uuid4())
        root.mkdir(parents=True, mode=0o700)
        export = root / "canonical"
        try:
            manifest = self._project(room_id).materialize_snapshot(export, source["binding"]["revision"])
            prepared = native_workspace.prepare_retained_workspace(root / "receiver", export, manifest, state["project"], changes["files"],
                                                                    baseline_packs=self._baseline_packs(room_id))
            for checked in (state, prepared):
                fresh = native_workspace.collect_changes(checked["project"], checked, source["write_paths"], resolved_conflicts=[])
                if (fresh["blocked"] or self._native_metadata_observation(checked, fresh, source["write_paths"], [])["files"]
                        != partial["observation"]["files"]):
                    raise RoomError("native_recovery_unpublished_changes")
            previous = self.store.native_workspace(room_id, partial["receiver"])
            if previous:
                archive = previous.get("partial_archive")
                prior = native_workspace.collect_changes(previous["project"], previous, archive["paths"] if archive else [], resolved_conflicts=[])
                if (prior["blocked"] or prior["files"] and not archive or previous.get("conflicts")
                        or archive and self._native_metadata_observation(previous, prior, archive["paths"], [])["files"] != archive["observation"]["files"]):
                    raise RoomError("native_recovery_unpublished_changes")
        except BaseException:
            import shutil
            shutil.rmtree(root, ignore_errors=True)  # This call made it; nothing else is inside.
            raise
        finally:
            import shutil
            if export.exists():
                shutil.rmtree(export)
        prepared.update(revision=manifest["revision"], index_sha256=manifest["index_sha256"], blocked=[])
        partial["receiver_previous_project"] = (self.store.native_workspace(room_id, partial["receiver"]) or {}).get("project")
        return prepared

    def _discard_partial_receiver(self, room_id, receiver, prepared):
        current = self.store.native_workspace(room_id, receiver)
        if current is None or current["project"] != prepared["project"]:
            import shutil
            tree = Path(prepared["project"]).parent
            shutil.rmtree(tree)
            # The handover's own folder goes too once it holds nothing else.
            if tree.parent.parent == self.workspace.parent / "native-transfers" / room_id:
                with contextlib.suppress(OSError):
                    tree.parent.rmdir()

    @contextlib.contextmanager
    def _one_action(self, room_id):
        """One user action (a send, a continue) reads its room several times
        before it acts. Inside it, the stat walk over every file each partner
        holds is made once, not once per read: in a large project that walk
        alone took seconds each time, all on the loop every room shares. What
        releases work is still the fresh audit recover-native runs off the
        loop, and the store's own check of the run binding."""
        try:
            room_id = self.store.snapshot(room_id, events=False)["room"]["id"]
        except RoomError:
            pass
        outer = room_id in self._actions
        self._actions.add(room_id)
        try:
            yield
        finally:
            if not outer:
                self._actions.discard(room_id)
                self._action_audits.pop(room_id, None)

    def _recovery_display(self, snapshot, requirements, kind, audit, *, reuse):
        """Run a recovery audit for display, or reuse the last one's outcome.
        Returns (audit result, None) or (None, refusal code).

        This only decides what the button shows. recover-native itself audits
        afresh, off the loop, before it acts, so nothing here releases work.

        A poll (reuse=True) reuses an outcome while the key and the expiry
        both hold. At the expiry the key is taken again (records, and a stat
        of every file each partner holds); while it is unchanged the outcome
        stands without another audit, for _RECOVERY_DISPLAY_MAX_SECONDS from
        the audit that produced it. Re-auditing an unmoved large room at every
        expiry kept the service at a fifth of a core while its window was open.
        Changes the key cannot see (a new file inside an unlisted folder,
        evidence stored where the key does not look) show within that maximum. Where the last audit took seconds (a large project), a poll
        never runs the next one itself: it answers with the last outcome and
        the audit runs on a thread, so reading one room cannot hold every
        other request for those seconds.

        An action (reuse=False) reads the room several times on its way to
        acting. It reuses an outcome made moments ago only while the whole key
        still matches, stat signature of every private tree included; an edit
        in between audits again at once.

        A poll may run on a thread (see _display_read) while an action reads
        the room on the loop: a poll keeps what it found only if the entry it
        read is still there (_recovery_keep), so it never replaces an action's
        newer audit."""
        room_id = snapshot["room"]["id"]
        now = self.clock()
        cached = self._recovery_displays.get(room_id)
        if not reuse:
            acting = room_id in self._actions
            walked = self._action_audits.get(room_id)
            if (acting and cached is not None and walked is not None and cached[3] == walked
                    and walked == self._recovery_display_key(snapshot, requirements, kind, trees=False)):
                return cached[2]   # This same action already walked the trees for these same records.
            started = time.perf_counter()
            key = self._recovery_display_key(snapshot, requirements, kind)
            walk = time.perf_counter() - started
            if acting:
                self._action_audits[room_id] = self._recovery_display_key(snapshot, requirements, kind, trees=False)
            if cached is not None and cached[0] == key and 0 <= now - cached[1] <= _ACTION_AUDIT_SECONDS:
                return cached[2]
            outcome = self._recovery_outcome(audit, snapshot)
            # Dated from when the audit ended: a large room's audit alone can
            # outlast the window, and the action's next read comes right after.
            audited = self.clock()
            entry = (key, audited, outcome, self._recovery_display_key(snapshot, requirements, kind, trees=False), walk,
                     self._recovery_display_expiry(time.perf_counter() - started), audited)
            with self._shared_lock:
                self._recovery_displays[room_id] = entry
            return outcome
        # An unmoved room's outcome is renewed at each expiry, never past the
        # maximum counted from the audit that produced it.
        fresh = (cached is not None and cached[1] <= now < cached[1] + cached[5]
                 and now < cached[6] + _RECOVERY_DISPLAY_MAX_SECONDS)
        # The room's own records are compared on every poll. The key also walks
        # every file each partner holds; where that walk was itself slow (a
        # large project), it is repeated only with the audit, and a change
        # inside a tree shows at the expiry, as the rest the key cannot see.
        records = self._recovery_display_key(snapshot, requirements, kind, trees=False)
        if fresh and cached[3] == records and cached[4] >= _DISPLAY_REUSE_MIN_COST:
            return cached[2]
        slow = cached is not None and cached[5] > _RECOVERY_DISPLAY_SECONDS and not self._closed
        if not (slow and not (fresh and cached[3] == records)):
            started = time.perf_counter()
            key = self._recovery_display_key(snapshot, requirements, kind)
            walk = time.perf_counter() - started
            if fresh and cached[0] == key:
                self._recovery_keep(room_id, cached, (key, cached[1], cached[2], records, walk, cached[5], cached[6]))
                return cached[2]
            if self._recovery_unmoved(cached, key, now):
                self._recovery_keep(room_id, cached, (key, now, cached[2], records, walk, cached[5], cached[6]))
                return cached[2]
        if slow:
            with self._shared_lock:
                begin = room_id not in self._recovery_refreshing
                self._recovery_refreshing.add(room_id)
            if begin:
                view = {**snapshot, "current_run": dict(snapshot["current_run"])}
                threading.Thread(target=self._refresh_recovery_display, daemon=True,
                                 args=(view, requirements, kind, audit, records, cached, now)).start()
            return cached[2]
        outcome = self._recovery_outcome(audit, snapshot)
        self._recovery_keep(room_id, cached, (key, now, outcome, records, walk,
                                              self._recovery_display_expiry(time.perf_counter() - started), now))
        return outcome

    def _recovery_keep(self, room_id, read, entry):
        """Keep a display audit's entry unless the one it read (None: none)
        was replaced meanwhile: an action's own audit since then is newer."""
        with self._shared_lock:
            if self._recovery_displays.get(room_id) is read:
                self._recovery_displays[room_id] = entry

    @staticmethod
    def _recovery_unmoved(cached, key, now):
        """Past its expiry, yet nothing the key reads has moved since the audit
        behind it, and that audit is not older than the maximum."""
        return (cached is not None and cached[0] == key
                and cached[6] <= now < cached[6] + _RECOVERY_DISPLAY_MAX_SECONDS)

    @staticmethod
    def _recovery_outcome(audit, snapshot):
        try:
            return (audit(snapshot), None)
        except (RoomError, ProjectWorkspaceError, native_workspace.NativeWorkspaceError) as error:
            return (None, error.code)

    @staticmethod
    def _recovery_display_expiry(spent):
        # An audit that took seconds (it reads every private tree) is kept for
        # ten times as long as it took.
        return min(_RECOVERY_DISPLAY_MAX_SECONDS, max(_RECOVERY_DISPLAY_SECONDS, 10 * spent))

    def _refresh_recovery_display(self, view, requirements, kind, audit, records, replaced, now):
        """The slow audit behind one room's button, on its own thread."""
        room_id = view["room"]["id"]
        try:
            started = time.perf_counter()
            key = self._recovery_display_key(view, requirements, kind)
            walk = time.perf_counter() - started
            if self._recovery_unmoved(replaced, key, now):
                self._recovery_keep(room_id, replaced, (key, now, replaced[2], records, walk, replaced[5], replaced[6]))
                return
            outcome = self._recovery_outcome(audit, view)
            self._recovery_keep(room_id, replaced, (key, now, outcome, records, walk,
                                                    self._recovery_display_expiry(time.perf_counter() - started), now))
        except Exception:
            # The room moved under the audit (or it failed some other way):
            # drop what is shown so the next read audits in place.
            with self._shared_lock:
                if self._recovery_displays.get(room_id) is replaced:
                    self._recovery_displays.pop(room_id, None)
        finally:
            with self._shared_lock:
                self._recovery_refreshing.discard(room_id)

    def _recovery_display_key(self, snapshot, requirements, kind, *, trees=True):
        """What a recovery audit reads, taken before it runs: the room's
        records (requirements, members, jobs, calls, run binding, latest event),
        the shared head, each private tree's stored state and stat signature,
        and the stat signature of the evidence files recoveries check (this
        room's native receipts, and each known session's Kimi wire and Claude
        transcript). A change during the audit then misses the next poll's key."""
        from .kimi_acp import ACPError, session_wire
        room_id = snapshot["room"]["id"]
        run, project, team = snapshot["current_run"], snapshot.get("project") or {}, snapshot.get("team") or {}
        from . import folder_workspace
        records = [requirements, snapshot["native_executions"], snapshot["members"]]
        named = sorted({name for name in _field_strings(requirements, {"write_paths", "paths"}) if name})
        sessions = sorted({name for name in _field_strings(records, {"session_id"}) if name})
        receipts = self.workspace.parent / "native-receipts" / room_id
        evidence = [str(receipts), *sorted(_field_strings(records, {"receipt_path"}))]
        try:
            evidence += sorted(entry.path for entry in os.scandir(receipts))
        except OSError:
            pass
        walk, trees = trees, []
        session_homes = self.store.native_session_homes(room_id) if sessions and walk else {}
        for provider, raw in self.store.native_workspace_rows(room_id) if walk else ():
            stored = hashlib.sha256(raw.encode("utf-8", "surrogateescape")).hexdigest()
            paths = self._signature_paths.get((room_id, provider, stored))
            if paths is None:
                state = json.loads(raw)
                archive = state.get("partial_archive") or {}
                own = [*(archive.get("paths") or []), *(state.get("retained_paths") or []),
                       *(state.get("carried_paths") or [])]
                paths = native_workspace.signature_paths(state, own)
                if len(self._signature_paths) >= 64:
                    self._signature_paths.clear()
                self._signature_paths[(room_id, provider, stored)] = paths
                root = str(state["project"])
            else:
                root = paths[0]
            extra = [os.path.join(root, name) for name in named]
            trees.append([provider, stored, native_workspace.tree_signature(paths + tuple(extra))])
            for session in sessions:
                home = session_homes.get(session)
                evidence.append(str(adapters.native_home("claude", home) / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", root)
                                    / (session + ".jsonl")))
                try:
                    evidence.append(str(session_wire(root, session, **({"home": home} if home else {}))))
                except ACPError:  # Not a Kimi session ID: no wire to watch.
                    pass
        # "excluded": the audit also depends on which directories a private
        # tree leaves out; an outcome judged under other rules is not this one.
        records = {"kind": kind, "requirements": requirements, "calls": snapshot["native_executions"],
                   "excluded": sorted(folder_workspace._EXCLUDED_DIRS),
                   "members": [[member[key] for key in ("id", "status", "session_id", "identity_uncertain")]
                               for member in snapshot["members"]],
                   "jobs": [[job["id"], job["status"], job["error"]] for job in snapshot["jobs"]],
                   "last_seq": snapshot["events"][-1]["seq"] if snapshot["events"] else None,
                   "room": [snapshot["room"][key] for key in ("status", "updated_at", "lifecycle_state")],
                   "run": [run["id"], run.get("status"), run.get("revision"), run.get("digest")],
                   "team": [team.get("phase"), team.get("stop_reason")],
                   "objective": [(snapshot.get("objective") or {}).get(key) for key in ("id", "status", "stop_reason")],
                   "project": [project.get("available"), project.get("revision"), project.get("snapshot_sha256")],
                   "trees": trees, "evidence": native_workspace.tree_signature(evidence) if walk else None}
        return hashlib.sha256(json.dumps(records, sort_keys=True, default=str).encode()).hexdigest()

    def _audit_native_recovery(self, snapshot, receivers=None, *, fresh_quota=False, generic=False):
        requirements = self.store.native_recovery_requirements(snapshot["room"]["id"], generic=generic)
        legacy, review = requirements["legacy"], requirements["review"]
        attestation = self._legacy_native_recovery_attestation(snapshot["room"]["id"], legacy) if legacy else None
        if review:
            attestation = self._audit_native_review_recovery(snapshot, review)
        fenced, nonwork = requirements["fenced"], requirements["nonwork"]
        permission_restore, candidate = requirements["permission_restore"], requirements["metadata"]
        partials = requirements["partials"]
        retained_by_provider = {item["provider"]: item for item in partials}
        fenced_retained = {item["provider"]: item for item in fenced["retained_peers"]} if fenced else {}
        retained_by_provider.update(fenced_retained)
        fenced_observations = []
        if candidate:
            retained_by_provider[candidate["provider"]] = candidate
        metadata_correction, partial_works = None, []
        called = {entry["provider"] for entry in snapshot["native_executions"]}
        checked = []
        board = ((requirements.get("context_limit") or {}).get("decision_board")
                 or requirements.get("unconfirmed_restart") or {})
        board_retained = []
        # Abandoning ended calls never waits on a private tree: what a partner
        # left outside every task's paths is reported to the next run, where
        # its owner keeps or restores it. Nothing is published by this audit.
        abandoning, unowned = bool(requirements.get("unconfirmed_restart")), []
        sessions = _sessions(snapshot)
        states = {member["id"]: self.store.native_workspace(snapshot["room"]["id"], member["id"]) for member in sessions}

        def scope(member):
            state, retained = states[member["id"]], retained_by_provider.get(member["id"])
            archive = state.get("partial_archive")
            return (retained["write_paths"] if retained and member["id"] == retained["provider"]
                    else archive["paths"] if archive else board.get("paths", {}).get(member["id"], []))

        # Each private tree is read on its own (a large project takes seconds per tree), so all of
        # them are read at once. What each read found, or the error it raised, is then judged below
        # exactly where and in the order the sequential read did.
        collected = _collect_in_parallel({member["id"]: (lambda member=member: native_workspace.collect_changes(
            states[member["id"]]["project"], states[member["id"]], scope(member), resolved_conflicts=[]))
            for member in sessions if states[member["id"]] is not None})
        for member in sessions:
            state = states[member["id"]]
            retained = retained_by_provider.get(member["id"])
            if state is None:
                if member["id"] in called:
                    if not abandoning:
                        raise RoomError("native_recovery_workspace_unavailable")
                    unowned.append({"provider": member["id"], "unreadable": True})
                continue
            try:
                archive = state.get("partial_archive")
                allowed = scope(member)
                changes = collected[member["id"]]()
            except (native_workspace.NativeWorkspaceError, OSError, ValueError):
                if not abandoning:
                    raise RoomError("native_recovery_unpublished_changes") from None
                unowned.append({"provider": member["id"], "unreadable": True})
                continue
            if changes["blocked"] or changes["files"] and not allowed:
                if not abandoning:
                    raise RoomError("native_recovery_unpublished_changes")
                unowned.append({"provider": member["id"], "paths": sorted(item["path"] for item in changes["blocked"])})
            if member["id"] in (receivers or {}).values() and retained is None and state.get("conflicts"):
                raise RoomError("native_recovery_unpublished_changes")
            if archive:
                actual = self._native_metadata_observation(state, changes, archive["paths"], [])
                if actual["files"] != archive["observation"]["files"]:
                    if not abandoning:
                        raise RoomError("native_recovery_unpublished_changes")
                    unowned.append({"provider": member["id"], "paths": sorted(archive["paths"])})
                if member["id"] in fenced_retained:
                    fenced_observations.append({"candidate": retained,
                        "observation": self._audit_native_metadata_candidate(snapshot, retained, state, changes)})
            elif retained is None and member["id"] not in fenced_retained and member["id"] in board.get("paths", {}):
                # The owner's own resumed task paths; it publishes them through that task.
                if changes["files"]:
                    board_retained.append({"provider": member["id"], "files": [
                        {"path": file["path"], "sha256": file["sha256"]} for file in changes["files"]]})
            elif allowed or member["id"] in fenced_retained or retained is not None and member["id"] == retained["provider"]:
                # A retained task with no write paths still goes through the audit:
                # its private tree must hold no change, and the task is handed over.
                observation = self._audit_native_metadata_candidate(snapshot, retained, state, changes)
                if retained.get("recovery_ancestry"):
                    # Later empty-plan calls could have changed an authorized
                    # report. Freeze these CURRENT bytes, not an old result or
                    # external receipt, and make the first reader check S/D.
                    observation = {**observation, "intervening_plan_job_ids": retained["recovery_ancestry"]["plan_job_ids"],
                                   "historical_immutability_unconfirmed": True}
                if candidate and retained == candidate:
                    metadata_correction = {"candidate": candidate, "observation": observation}
                elif member["id"] in fenced_retained:
                    fenced_observations.append({"candidate": retained, "observation": observation})
                else:
                    partial_works.append({"candidate": retained, "observation": observation,
                        "receiver": (receivers or {}).get(retained["job_id"], retained["provider"])})
                    if retained.get("requires_quota_failure_audit"):
                        partial_works[-1]["quota_failure_receipt"] = self._audit_native_quota_failure(snapshot, retained, fresh=fresh_quota)
                    if retained.get("requires_revision_hint_audit") or retained.get("requires_retained_scope_audit"):
                        partial_works[-1]["source_rejection"] = {
                            "kind": "native_unpublished_work" if retained.get("requires_retained_scope_audit") else "native_base_revision_hint", "inferred_by_exclusion": True,
                            "job_id": retained["job_id"], "binding": retained["binding"]}
            checked.append({"provider": member["id"], "revision": state["revision"], "index_sha256": state["index_sha256"],
                            "files": [{"path": entry["path"], "sha256": entry["sha256"]} for entry in state["files"]]})
        if len(partial_works) != len(partials) or candidate and metadata_correction is None:
            raise RoomError("native_recovery_workspace_unavailable")
        if review:
            checked.append({"review_recovery": attestation})
        if nonwork:
            attestation = self._audit_native_nonwork_recovery(snapshot, nonwork)
            checked.append({"nonwork_recovery": attestation})
        if permission_restore:
            attestation = self._audit_native_nonwork_permission(snapshot, permission_restore)
            checked.append({"permission_restore": attestation})
        if requirements.get("quota_checkpoint"):
            attestation = self._audit_native_quota_checkpoint(snapshot, requirements["quota_checkpoint"])
            checked.append({"quota_checkpoint": attestation})
        if requirements.get("context_limit"):
            attestation = self._audit_native_context_limit_recovery(snapshot, requirements["context_limit"])
            if board_retained and attestation["recovery_kind"] != "native_compaction_quota":
                raise RoomError("native_recovery_unpublished_changes")
            if board:
                attestation["retained_board_work"] = board_retained
            checked.append({"context_limit": attestation})
        if fenced:
            attestation = self._audit_native_fenced_recovery(snapshot, fenced)
            attestation["retained_peers"] = sorted(fenced_observations, key=lambda item: item["candidate"]["job_id"])
            checked.append({"fenced_recovery": attestation})
        if requirements.get("unconfirmed_restart"):
            # The loop above refused every unpublished change outside the
            # owners' own unfinished task paths; those stay for the owner.
            attestation = {"recovery_kind": "native_unconfirmed_restart", "candidate": requirements["unconfirmed_restart"],
                           "retained_owner_work": board_retained, "unowned_private_changes": unowned,
                           # Nobody has looked when the host continues by itself: the owner of
                           # each ended call does, read-only, first. A user who continues has seen the stop.
                           "scene_checks": self._scene_checks(snapshot, requirements["unconfirmed_restart"], states)
                                           if _BY_HOST.get() else [],
                           "current_binding": {"run_id": snapshot["current_run"]["id"], "revision": snapshot["current_run"]["revision"],
                                               "digest": snapshot["current_run"]["digest"]},
                           "old_commands_accepted": False}
            checked.append({"unconfirmed_restart": attestation})
        return (hashlib.sha256(json.dumps([checked, metadata_correction, partial_works], sort_keys=True).encode()).hexdigest(),
                attestation, metadata_correction, partial_works)

    def _scene_checks(self, snapshot, restart, states):
        """What each work call that ended on its own task left in its owner's tree.

        The restart abandons those calls; before working again, each owner
        looks at exactly this scene read-only (see inspect_native_partial_after_recovery).
        Changes the tree already held outside the task's paths are recorded as
        found, so the check is held only to not adding to them. A tree that
        cannot be read gets no check: its owner is told in previous_stop instead.
        """
        # Only a stop whose outcome is unknown, and only the calls that ended that way:
        # a call the stop itself cut off (invoke_interrupted) is no mystery to its owner.
        if not continues_after_recovery_audit(restart.get("stop_reason")):
            return []
        tasks = {task["id"]: task for task in snapshot["team"]["tasks"]}
        checks = []
        for ended in restart.get("ended_work", []):
            task, state = tasks.get(ended["task_id"]), states.get(ended["provider"])
            if (task is None or state is None or task["owner"] != ended["provider"]
                    or ended["error"] in {"invoke_interrupted", "service_shutdown", "service_restarted"}):
                continue
            try:
                changes = native_workspace.collect_changes(state["project"], state, task["write_paths"], resolved_conflicts=[])
            except (native_workspace.NativeWorkspaceError, OSError, ValueError):
                continue
            observation = self._native_metadata_observation(state, changes, task["write_paths"], [])
            observation.update(scene_check={"source_job_id": ended["job_id"], "error": ended["error"],
                                            "stop_reason": restart["stop_reason"]},
                               found_outside_task={item["path"]: self._private_digest(state, item["path"])
                                                   for item in changes["blocked"]})
            checks.append({**ended, "observation": observation})
        return checks

    def _unexpected_outside(self, changes, expected, state):
        """Changes outside the task's paths that a scene check did not find there, byte for byte, already."""
        found = (expected or {}).get("found_outside_task") or {}
        return [item for item in changes["blocked"]
                if item["path"] not in found or self._private_digest(state, item["path"]) != found[item["path"]]]

    def _audit_native_quota_checkpoint(self, snapshot, candidate):
        state = self.store.native_workspace(snapshot["room"]["id"], candidate["provider"])
        current, current_digest = project_state(self._project(snapshot["room"]["id"]))
        binding = candidate["binding"]
        if (state is None or current["revision"] != binding.get("revision")
                or current_digest != binding.get("digest")
                or state["revision"] != binding.get("revision") or state["index_sha256"] != binding.get("index_sha256")
                or self._project(snapshot["room"]["id"]).index_sha256(current["revision"]) != binding.get("index_sha256")):
            raise RoomError("native_recovery_binding_changed")
        def matches(prompt):
            if "CONTEXT DATA:\n" not in prompt:
                return False
            context = adapters._strict_json(prompt.split("CONTEXT DATA:\n", 1)[1])
            if not isinstance(context, dict) or not isinstance(context.get("job"), dict):
                return False
            expected = {"id": candidate["job_id"], "run_id": candidate["run_id"], "job_phase": candidate["phase"],
                "revision": candidate["plan_revision"], "task_id": None, "result_version": candidate["result_version"],
                "assignment_epoch": candidate["assignment_epoch"], "plan_author": candidate["plan_author"]}
            actual_tasks = [{key: task.get(key) for key in ("id", "owner", "status", "result_version", "assignment_epoch", "result_digest")}
                            for task in context.get("team", {}).get("tasks", [])]
            return (all(context["job"].get(key) == value for key, value in expected.items())
                and context.get("self") == candidate["provider"] and context.get("native_permission") == candidate["permission"]
                and {member["id"] for member in context.get("members", [])} == set(self.store.partner_ids(snapshot["room"]["id"]))
                and sorted(actual_tasks, key=lambda item: item["id"]) == candidate["tasks"])
        try:
            receipt = native_adapters.claude_quota_recovery_proof(state["project"], candidate["session_id"],
                claimed_at=candidate["claimed_at"], finished_at=candidate["finished_at"], validate_prompt=matches,
                receipt_dir=self.workspace.parent / "native-receipts" / snapshot["room"]["id"],
                **self._session_home_argument(snapshot["room"]["id"], candidate["provider"], candidate["session_id"]))
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            receipt = None
        if receipt is None:
            raise RoomError("native_recovery_diagnostic_unconfirmed")
        return {"recovery_kind": "native_quota_checkpoint", "candidate": candidate,
                "receipt": receipt, "old_commands_accepted": False}

    async def _resume_quota_checkpoint(self, room_id, binding):
        async with self._run_controls.setdefault(room_id, asyncio.Lock()):
            snapshot = self._snapshot(room_id)
            self._expected_run(snapshot, **binding)
            candidate = self.store.native_quota_checkpoint_candidate(room_id)
            if candidate is None:
                raise RoomError("native_recovery_binding_changed")
            retired = snapshot["objective"]["retired_partners"]
            members = [member["id"] for member in snapshot["members"]
                       if member["id"] != candidate["provider"] and member["id"] not in retired]
            blocked = await self._guard_objective_availability(members, snapshot["objective"]["execution_policy"])
            operation = asyncio.create_task(asyncio.to_thread(self._audit_native_recovery, snapshot))
            try:
                await asyncio.wait({operation})
                digest, attestation, _, partials = operation.result()
            except asyncio.CancelledError:
                while not operation.done():
                    try:
                        await asyncio.wait({operation})
                    except asyncio.CancelledError:
                        continue
                await asyncio.gather(operation, return_exceptions=True)
                raise
            if partials or self._audit_native_quota_checkpoint(snapshot, candidate) != attestation:
                raise RoomError("native_recovery_binding_changed")
            fresh = self._snapshot(room_id)
            self._expected_run(fresh, **binding)
            if fresh["current_run"].get("native_recovery_reason") is not None:
                raise RoomError(fresh["current_run"]["native_recovery_reason"])
            self.store.resume_quota_checkpoint(room_id, candidate, attestation, audit_digest=digest, quota_blocked=blocked)
            self._wake(room_id)

    def _kimi_turn_model(self, room_id, candidate):
        """The model a Kimi call really ran. A room that left the choice to the
        tool (no model) records it only in the call's own receipt, which must
        name one kimi-code/ model for that session; otherwise nothing is proven."""
        if candidate.get("model") is not None:
            return candidate["model"]
        directory = self.workspace.parent / "native-receipts" / room_id
        models = set()
        try:
            for entry in directory.iterdir():
                if entry.suffix != ".jsonl" or entry.is_symlink():
                    continue
                if not candidate["claimed_at"] <= entry.stat().st_mtime <= candidate["finished_at"]:
                    continue
                with os.fdopen(os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                    raw = stream.read(4097)
                if len(raw) > 4096 or not raw.endswith(b"\n"):
                    continue
                native = adapters._strict_json(raw)
                if isinstance(native, dict) and native.get("type") == "kimi_native_turn" and native.get("session_id") == candidate["session_id"]:
                    models.add(native.get("model"))
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return None
        model = next(iter(models)) if len(models) == 1 else None
        return model if isinstance(model, str) and model.startswith("kimi-code/") else None

    def _audit_native_context_limit_recovery(self, snapshot, candidate, *, quota=False):
        from .kimi_acp import compaction_quota_recovery_proof, context_limit_recovery_proof, quota_failure_recovery_proof
        model = self._kimi_turn_model(snapshot["room"]["id"], candidate)
        if model is None:
            raise RoomError("native_recovery_diagnostic_unconfirmed")
        candidate = {**candidate, "model": model}
        state = self.store.native_workspace(snapshot["room"]["id"], candidate["provider"])
        current, current_digest = project_state(self._project(snapshot["room"]["id"]))
        binding = candidate.get("binding") or {}
        if (state is None or current["revision"] != binding.get("revision")
                or current_digest != binding.get("digest")
                or state["revision"] != binding.get("revision") or state["index_sha256"] != binding.get("index_sha256")
                or self._project(snapshot["room"]["id"]).index_sha256(current["revision"]) != binding.get("index_sha256")):
            raise RoomError("native_recovery_binding_changed")

        def matches(prompt):
            suffix = "\nReturn your final answer as one JSON object matching this schema, without Markdown fences:\n"
            if "CONTEXT DATA:\n" not in prompt:
                return False
            text, separator, schema_text = prompt.split("CONTEXT DATA:\n", 1)[1].rpartition(suffix)
            if not separator:
                return False
            context = adapters._strict_json(text)
            if not isinstance(context, dict) or not isinstance(context.get("job"), dict):
                return False
            job = context["job"]
            expected = {"id": candidate["job_id"], "run_id": candidate["run_id"], "job_phase": candidate["phase"],
                "revision": candidate["plan_revision"], "task_id": candidate["task_id"],
                "result_version": candidate["result_version"], "assignment_epoch": candidate["assignment_epoch"],
                "plan_author": candidate["plan_author"]}
            return (all(job.get(key) == value for key, value in expected.items())
                and context.get("self") == candidate["provider"] and context.get("native_permission") == candidate["permission"]
                and {member["id"] for member in context.get("members", [])} == set(self.store.partner_ids(snapshot["room"]["id"]))
                and self._native_receipt_schema_matches(adapters._strict_json(schema_text), context, candidate["provider"],
                    candidate["phase"], can_propose=candidate["provider"] == candidate["plan_author"]))
        kind = "native_quota_failure" if quota else "native_context_limit"
        try:
            prove = quota_failure_recovery_proof if quota else context_limit_recovery_proof
            arguments = dict(claimed_at=candidate["claimed_at"], finished_at=candidate["finished_at"],
                             model=candidate["model"], validate_prompt=matches)
            with adapters.account_home("kimi", self._session_home(snapshot["room"]["id"], candidate["provider"], candidate["session_id"])):
                receipt = prove(Path(state["project"]), candidate["session_id"], **arguments)
                if receipt is None and not quota:
                    # The same exact compaction may instead prove a typed quota refusal.
                    receipt = compaction_quota_recovery_proof(Path(state["project"]), candidate["session_id"], **arguments)
                    kind = "native_compaction_quota"
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            receipt = None
        if receipt is None:
            raise RoomError("native_recovery_diagnostic_unconfirmed")
        return {"recovery_kind": kind, "candidate": candidate,
            "current_binding": {"run_id": snapshot["current_run"]["id"], "revision": snapshot["current_run"]["revision"],
                                "digest": snapshot["current_run"]["digest"]},
            "receipt": receipt, "old_commands_accepted": False}

    def _audit_native_quota_failure(self, snapshot, candidate, *, fresh=False):
        from .kimi_acp import session_wire
        source = candidate["quota_failure_source"]
        resolved = self._kimi_turn_model(snapshot["room"]["id"], source)
        if resolved is None:
            raise RoomError("native_recovery_diagnostic_unconfirmed")
        source = {**source, "model": resolved}
        state = self.store.native_workspace(snapshot["room"]["id"], source["provider"])
        if state is None:
            raise RoomError("native_recovery_workspace_unavailable")
        path = session_wire(Path(state["project"]), source["session_id"],
                            **self._session_home_argument(snapshot["room"]["id"], source["provider"], source["session_id"]))
        try:
            if any(part.is_symlink() for part in (path, *path.parents)):
                raise ValueError
            info = path.stat()
            directory = self.workspace.parent / "native-receipts" / snapshot["room"]["id"]
            if any(part.is_symlink() for part in (directory, *directory.parents)):
                raise ValueError
            entries = []
            for entry in directory.iterdir():
                if entry.suffix != ".jsonl" or entry.is_symlink():
                    continue
                receipt_info = entry.stat()
                if source["claimed_at"] <= receipt_info.st_mtime <= source["finished_at"]:
                    checked_id(entry.stem)
                    entries.append((entry, receipt_info.st_ino, receipt_info.st_size, receipt_info.st_mtime_ns))
            key = (json.dumps(source, sort_keys=True), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
                   tuple(sorted((str(item[0]), *item[1:]) for item in entries)))
        except (OSError, ValueError, TypeError, KeyError):
            raise RoomError("native_recovery_diagnostic_unconfirmed") from None
        cache = getattr(self, "_quota_failure_proofs", {})
        if not fresh and key in cache:
            return cache[key]
        receipt = self._audit_native_context_limit_recovery(snapshot, source, quota=True)["receipt"]
        try:
            matches = []
            for entry, inode, size, mtime in entries:
                with os.fdopen(os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                    before = os.fstat(stream.fileno())
                    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                        raise ValueError
                    raw = stream.read(4097)
                    after = os.fstat(stream.fileno())
                if ((before.st_ino, before.st_size, before.st_mtime_ns) != (inode, size, mtime)
                        or (after.st_ino, after.st_size, after.st_mtime_ns) != (inode, size, mtime)):
                    raise ValueError
                if before.st_size != len(raw) or len(raw) > 4096 or not raw.endswith(b"\n"):
                    continue
                native = adapters._strict_json(raw)
                if not isinstance(native, dict) or native.get("type") != "kimi_native_turn" or native.get("session_id") != source["session_id"]:
                    continue
                if (native.get("model") != source["model"] or native.get("permission") != source["permission"]
                        or native.get("cleanup_confirmed") is not True or "proof" not in native or native["proof"] is not None
                        or any(type(native.get(key)) is not int or native[key] != source[key] for key in ("tool_calls", "tool_results"))):
                    raise ValueError
                matches.append(hashlib.sha256(raw).hexdigest())
            if len(matches) != 1:
                raise ValueError
            receipt = {**receipt, "native_receipt_sha256": matches[0]}
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            raise RoomError("native_recovery_diagnostic_unconfirmed") from None
        # Display-only cache; exact native bytes and all S/D are re-read at commit.
        self._quota_failure_proofs = {key: receipt}
        return receipt

    @staticmethod
    def _native_receipt_schema_matches(actual, context, provider, phase, *, can_propose=False):
        from itertools import combinations
        from .room_response_schema import (ADDED_COMMAND_KINDS, ADDED_FIELDS, ADDED_PHASE_FIELDS, ADDED_PHASE_KINDS,
                                           response_schema)
        common = dict(project=True, native=True, collaboration=True,
                      member_ids=tuple(member["id"] for member in context["members"]), provider=provider)
        # A receipt may predate the stable schema, or command kinds added since
        # its call was made (an upgrade mid-run); each of those remains genuine.
        phase_fields = ADDED_PHASE_FIELDS.get(phase, ())
        added = tuple(dict.fromkeys(ADDED_COMMAND_KINDS + ADDED_PHASE_KINDS.get(phase, ()) + ADDED_FIELDS + phase_fields))
        omitted = [frozenset(group) for size in range(len(added) + 1) for group in combinations(added, size)]
        # A field new only to this phase's own schema was always in the stable union.
        expected = ([response_schema(**common, team_phase=phase, can_propose=can_propose, omit_kinds=omit) for omit in omitted]
                    + [response_schema(**common, stable=True, omit_kinds=omit)
                       for omit in dict.fromkeys(omit - frozenset(phase_fields) for omit in omitted)])
        def normalized(value, *, property_map=False):
            if isinstance(value, dict):
                # Enum order and description annotations do not change schema
                # validation. A property NAMED description is still a real field.
                return {key: sorted(item, key=lambda entry: json.dumps(entry, sort_keys=True)) if key == "enum"
                        else normalized(item, property_map=key == "properties" and not property_map)
                        for key, item in value.items()
                        if property_map or key != "description" or not isinstance(item, str)}
            return [normalized(item) for item in value] if isinstance(value, list) else value
        return normalized(actual) in [normalized(schema) for schema in expected]

    def _audit_native_fenced_recovery(self, snapshot, candidate):
        """Attest an exact legacy formatting rejection, never execute its commands."""
        from .kimi_acp import session_wire
        room_id, binding = snapshot["room"]["id"], candidate["binding"]
        project = self._project(room_id)
        current, current_digest = project_state(project)
        state = self.store.native_workspace(room_id, candidate["provider"])
        if (state is None or current["revision"] != binding.get("revision")
                or current_digest != binding.get("digest")
                or project.index_sha256(current["revision"]) != binding.get("index_sha256")
                or state["revision"] != current["revision"] or state["index_sha256"] != binding["index_sha256"]
                or sorted(binding.get("files", []), key=lambda item: item["path"]) != sorted(
                    [{"path": file["path"], "sha256": file["sha256"]} for file in state["files"]
                     if file["path"] in candidate["write_paths"]], key=lambda item: item["path"])):
            raise RoomError("native_recovery_binding_changed")
        path = session_wire(Path(state["project"]), candidate["session_id"],
                            **self._session_home_argument(snapshot["room"]["id"], candidate["provider"], candidate["session_id"]))
        try:
            if any(part.is_symlink() for part in (path, *path.parents)):
                raise ValueError
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
                initial = os.fstat(stream.fileno())
                if not stat.S_ISREG(initial.st_mode):
                    raise ValueError
                raw = stream.read()
                final = os.fstat(stream.fileno())
            if (not raw.endswith(b"\n")
                    or (initial.st_ino, initial.st_size, initial.st_mtime_ns) != (final.st_ino, final.st_size, final.st_mtime_ns)):
                raise ValueError
            rows = [adapters._strict_json(line) for line in raw.splitlines()]
            if any(not isinstance(row, dict) or row.get("agentId") not in {None, "main"} for row in rows):
                raise ValueError
            matches, active = [], None
            for row in rows:
                tail_event = row.get("event") or {}
                tail_part = tail_event.get("part") or {}
                if matches and (row.get("type") in {"turn.started", "turn.ended"}
                        or row.get("type") == "context.append_loop_event" and (
                            tail_event.get("type", "").startswith("tool.")
                            or tail_part.get("type") in {"text", "tool_call", "tool_result"})
                        or row.get("type", "").startswith("tool.")):
                    raise ValueError
                if active is not None and row.get("type", "").startswith("tool."):
                    raise ValueError
                if row.get("type") == "turn.prompt":
                    if active is not None or matches:
                        raise ValueError
                    parts = row.get("input")
                    if not isinstance(parts, list) or len(parts) != 1 or parts[0].get("type") != "text":
                        continue
                    prompt = parts[0].get("text")
                    if not isinstance(prompt, str) or "CONTEXT DATA:\n" not in prompt:
                        continue
                    suffix = "\nReturn your final answer as one JSON object matching this schema, without Markdown fences:\n"
                    context_text, separator, schema_text = prompt.split("CONTEXT DATA:\n", 1)[1].rpartition(suffix)
                    context = adapters._strict_json(context_text)
                    job = context.get("job", {})
                    if job.get("id") != candidate["job_id"]:
                        continue
                    if (not separator or context.get("self") != candidate["provider"]
                            or job.get("run_id") != candidate["run_id"] or job.get("job_phase") != "work"
                            or job.get("revision") != candidate["plan_revision"] or job.get("task_id") != candidate["task_id"]
                            or job.get("result_version") != candidate["result_version"]
                            or job.get("assignment_epoch") != candidate["assignment_epoch"]
                            or context.get("native_permission") != "full_access"
                            or job.get("plan_author") != candidate["plan_author"]
                            or set(member["id"] for member in context["members"]) != set(self.store.partner_ids(room_id))
                            or not self._native_receipt_schema_matches(adapters._strict_json(schema_text), context,
                                candidate["provider"], "work", can_propose=candidate["can_propose"])):
                        raise ValueError
                    active = {"parts": [], "started": [], "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()}
                elif active is not None and row.get("type") == "turn.started":
                    active["started"].append(row.get("turnId"))
                elif active is not None and row.get("type") == "context.append_loop_event":
                    event = row.get("event") or {}
                    part = event.get("part") or {}
                    if event.get("type", "").startswith("tool.") or part.get("type") in {"tool_call", "tool_result"}:
                        raise ValueError
                    if part.get("type") == "text":
                        active["parts"].append(part["text"])
                elif active is not None and row.get("type") == "turn.ended":
                    if row.get("reason") != "completed" or type(row.get("turnId")) is not int:
                        raise ValueError
                    if active["started"] not in ([], [row["turnId"]]):
                        raise ValueError
                    text = "".join(active["parts"])
                    wrapped = re.fullmatch(r"```(?:json)?[ \t]*\r?\n([\s\S]*)\r?\n```", text.strip(), re.IGNORECASE)
                    if wrapped is None or not isinstance(adapters._strict_json(wrapped[1]), dict):
                        raise ValueError
                    # This proves only the adapter's former JSON-wrapper
                    # rejection. Old commands are never validated for replay
                    # or accepted as a result; fresh coordination owns that.
                    matches.append({"prompt_sha256": active["prompt_sha256"],
                        "response_sha256": hashlib.sha256(text.encode()).hexdigest(), "turn_id": row["turnId"]})
                    active = None
            if len(matches) != 1 or active is not None:
                raise ValueError
            directory = self.workspace.parent / "native-receipts" / room_id
            if any(part.is_symlink() for part in (directory, *directory.parents)):
                raise ValueError
            receipts = []
            for entry in directory.iterdir():
                if entry.suffix != ".jsonl" or entry.is_symlink():
                    continue
                checked_id(entry.stem)
                info = entry.stat()
                if not candidate["claimed_at"] <= info.st_mtime <= candidate["cleanup_at"]:
                    continue
                with os.fdopen(os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                    before = os.fstat(stream.fileno())
                    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                        raise ValueError
                    receipt_raw = stream.readline(4097)
                    if len(receipt_raw) > 4096 or not receipt_raw.endswith(b"\n"):
                        continue
                    receipt = adapters._strict_json(receipt_raw)
                    if (not isinstance(receipt, dict) or receipt.get("type") != "kimi_native_turn"
                            or receipt.get("session_id") != candidate["session_id"]):
                        continue
                    if before.st_size != len(receipt_raw):
                        raise ValueError
                    after = os.fstat(stream.fileno())
                if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
                    raise ValueError
                if (receipt.get("type") != "kimi_native_turn" or receipt.get("permission") != "full_access"
                        or receipt.get("cleanup_confirmed") is not True or "proof" not in receipt or receipt["proof"] is not None
                        or any(type(receipt.get(key)) is not int or receipt[key] != 0 for key in ("tool_calls", "tool_results"))):
                    raise ValueError
                receipts.append(hashlib.sha256(receipt_raw).hexdigest())
            if len(receipts) != 1:
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError, AttributeError, UnicodeError, RecursionError, RoomError):
            raise RoomError("native_recovery_diagnostic_unconfirmed") from None
        return {"recovery_kind": "kimi_fenced_schema_rejection", "candidate": candidate,
            "current_binding": {"run_id": candidate["run_id"], "revision": current["revision"], "digest": _project_digest(current)},
            "receipt": {"sha256": hashlib.sha256(raw).hexdigest(), "native_receipt_sha256": receipts[0], **matches[0]},
            "old_commands_accepted": False}

    def _audit_native_nonwork_permission(self, snapshot, candidate):
        """Attest the host's former Plan injection, not a general permission denial."""
        from .kimi_acp import session_wire
        project = self._project(snapshot["room"]["id"])
        current, current_digest = project_state(project)
        binding = candidate["binding"]
        if (current["revision"] != binding["revision"] or current_digest != binding["digest"]
                or project.index_sha256(current["revision"]) != binding["index_sha256"]):
            raise RoomError("native_recovery_binding_changed")
        state = self.store.native_workspace(snapshot["room"]["id"], candidate["provider"])
        path = session_wire(Path(state["project"]), candidate["session_id"],
                            **self._session_home_argument(snapshot["room"]["id"], candidate["provider"], candidate["session_id"]))
        try:
            if any(part.is_symlink() for part in (path, *path.parents)):
                raise ValueError
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError
                raw = stream.read()
            rows = [adapters._strict_json(line.decode()) for line in raw.splitlines()]
            if any(not isinstance(row, dict) for row in rows):
                raise ValueError
            prompts = [row for row in rows if row.get("type") == "turn.prompt"]
            terminals = [row for row in rows if row.get("type") == "turn.ended"]
            if len(prompts) != 1 or len(terminals) != 1 or terminals[0].get("reason") != "completed":
                raise ValueError
            parts = prompts[0]["input"]
            if len(parts) != 1 or parts[0].get("type") != "text":
                raise ValueError
            suffix = "\nReturn your final answer as one JSON object matching this schema, without Markdown fences:\n"
            context_text, separator, schema_text = parts[0]["text"].split("CONTEXT DATA:\n", 1)[1].rpartition(suffix)
            context = adapters._strict_json(context_text)
            if (not separator or context["job"]["id"] != candidate["job_id"]
                    or context["job"]["run_id"] != candidate["run_id"] or context["job"]["job_phase"] != "coordinate"
                    or context.get("self") != candidate["provider"] or not context.get("native_nonwork_inspection")
                    or context.get("native_permission") != "read_only"
                    or not self._native_receipt_schema_matches(adapters._strict_json(schema_text), context,
                                                               candidate["provider"], "user")):
                raise ValueError
            requests = {row["id"] for row in rows if row.get("type") == "interaction.request" and row.get("kind") == "approval"}
            cancelled = {row["id"] for row in rows if row.get("type") == "interaction.resolved"
                         and (row.get("response") or {}).get("decision") == "cancelled"}
            if (not requests or requests != cancelled
                    or not any(row.get("type") == "plan_mode.enter" for row in rows)
                    or not any(row.get("type") == "permission.set_mode" and row.get("mode") == "manual" for row in rows)):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError, AttributeError, UnicodeError, RecursionError):
            raise RoomError("native_recovery_diagnostic_unconfirmed") from None
        return {"recovery_kind": "host_nonwork_permission", "candidate": candidate,
                "current_binding": {"run_id": candidate["run_id"], "revision": current["revision"], "digest": _project_digest(current)},
                "receipt": {"sha256": hashlib.sha256(raw).hexdigest(), "native_plan_requests": len(requests)},
                "old_commands_accepted": False}

    def _audit_native_nonwork_recovery(self, snapshot, candidate):
        """Legacy diagnostic evidence permits new coordination, never old commands."""
        from .kimi_acp import session_wire
        binding = candidate["binding"]
        project = self._project(snapshot["room"]["id"])
        current, current_digest = project_state(project)
        if (current["revision"] != binding.get("revision") or current_digest != binding.get("digest")
                or project.index_sha256(current["revision"]) != binding.get("index_sha256")):
            raise RoomError("native_recovery_binding_changed")
        state = self.store.native_workspace(snapshot["room"]["id"], candidate["provider"])
        if (state is None or state["revision"] != binding["revision"] or state["index_sha256"] != binding["index_sha256"]):
            raise RoomError("native_recovery_binding_changed")
        path = session_wire(Path(state["project"]), candidate["session_id"],
                            **self._session_home_argument(snapshot["room"]["id"], candidate["provider"], candidate["session_id"]))
        try:
            if any(part.is_symlink() for part in (path, *path.parents)):
                raise ValueError
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(descriptor, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError
                raw = stream.read()
            matches, active = [], None
            for line in raw.splitlines():
                row = adapters._strict_json(line.decode("utf-8"))
                if not isinstance(row, dict):
                    raise ValueError
                if row.get("type") == "turn.prompt":
                    active = None
                    parts = row.get("input")
                    if not isinstance(parts, list) or len(parts) != 1 or parts[0].get("type") != "text":
                        continue
                    prompt = parts[0].get("text")
                    if not isinstance(prompt, str) or "CONTEXT DATA:\n" not in prompt:
                        continue
                    suffix = "\nReturn your final answer as one JSON object matching this schema, without Markdown fences:\n"
                    context_text, separator, schema_text = prompt.split("CONTEXT DATA:\n", 1)[1].rpartition(suffix)
                    if not separator:
                        raise ValueError
                    context = adapters._strict_json(context_text)
                    if not isinstance(context, dict):
                        raise ValueError
                    job = context.get("job", {})
                    if job.get("id") == candidate["job_id"]:
                        if (context.get("self") != candidate["provider"] or job.get("run_id") != candidate["run_id"]
                                or job.get("job_phase") != "plan" or job.get("revision") != candidate["plan_revision"]
                                or not self._native_receipt_schema_matches(adapters._strict_json(schema_text), context,
                                                                          candidate["provider"], "plan")):
                            raise ValueError
                        active = {"parts": [], "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()}
                elif active is not None and row.get("type") == "context.append_loop_event":
                    part = (row.get("event") or {}).get("part") or {}
                    if part.get("type") == "text":
                        active["parts"].append(part["text"])
                elif active is not None and row.get("type") == "turn.ended":
                    if row.get("reason") != "completed":
                        raise ValueError
                    text = "".join(active["parts"])
                    parsed = _response(text, partner_of(candidate["provider"]), self.store.partner_ids(snapshot["room"]["id"]),
                        project=True, team=True, native=True, native_phase="plan", can_propose=False)
                    if (any(parsed.get(key) for key in ("commands", "files", "edits", "resolved_conflicts"))
                            or not parsed["unchanged_paths"]):
                        raise ValueError
                    references = sorted(entry["path"] for entry in parsed["unchanged_paths"])
                    files = project.metadata_for_paths(references)
                    if {entry["path"] for entry in files} != set(references):
                        raise ValueError
                    matches.append({"prompt_sha256": active["prompt_sha256"], "response_sha256": hashlib.sha256(text.encode()).hexdigest(),
                                    "turn_id": row.get("turnId"), "references": [{"path": entry["path"], "sha256": entry["sha256"]} for entry in files]})
                    active = None
            if len(matches) != 1 or active is not None:
                raise ValueError
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, UnicodeError, RoomError, ProjectWorkspaceError):
            raise RoomError("native_recovery_diagnostic_unconfirmed") from None
        return {"recovery_kind": "native_nonwork_read_reference", "candidate": candidate,
                "current_binding": {"run_id": candidate["run_id"], "revision": current["revision"], "digest": _project_digest(current)},
                "receipt": {"sha256": hashlib.sha256(raw).hexdigest(), **matches[0]},
                "old_commands_accepted": False, "auxiliary_only": True, "external_effects_unconfirmed": True}

    def _audit_native_review_recovery(self, snapshot, candidate):
        """Prove only that the current result can receive a fresh review."""
        room_id, binding = snapshot["room"]["id"], candidate["binding"]
        project = self._project(room_id)
        actual, actual_digest = project_state(project)
        state = self.store.native_workspace(room_id, candidate["provider"])
        revision = binding.get("revision")
        if (state is None or type(revision) is not int or actual["revision"] < revision
                or project.index_sha256(revision) != binding.get("index_sha256")
                or project_state(project, revision)[1] != binding.get("digest")
                or state["revision"] != revision or state["index_sha256"] != binding.get("index_sha256")
                or state.get("conflicts") or snapshot["project"]["revision"] != actual["revision"]
                or snapshot["project"].get("snapshot_sha256") != actual_digest):
            raise RoomError("native_recovery_binding_changed")
        paths = candidate["write_paths"]
        baseline = project.metadata_for_paths(paths, revision=revision)
        expected = [{"path": file["path"], "sha256": file["sha256"]} for file in baseline]
        if (sorted(expected, key=lambda file: file["path"]) != sorted(binding.get("files", []), key=lambda file: file["path"])
                or sorted(candidate["result_files"], key=lambda file: file["path"]) != sorted(expected, key=lambda file: file["path"])):
            raise RoomError("native_recovery_binding_changed")
        for version in range(revision + 1, actual["revision"] + 1):
            if project.metadata_for_paths(paths, revision=version) != baseline:
                raise RoomError("native_recovery_binding_changed")
        receipt = self._native_review_receipt_attestation(room_id, candidate)
        return {"recovery_kind": "codex_nonterminal_review", "candidate": candidate, "receipt": receipt,
                "current_binding": {"run_id": snapshot["current_run"]["id"], "revision": actual["revision"],
                                    "digest": actual_digest}, "old_review_accepted": False}

    @staticmethod
    def _native_review_receipt_shape(stream, candidate):
        # This old privacy-filtered receipt has no final answer. It can prove
        # closed native activity for a NEW review, never validate an old accept.
        tools, completed = {}, set()
        diagnostics = turns = terminals = 0
        started = False
        digest = hashlib.sha256()
        for line in stream:
            digest.update(line)
            row = adapters._strict_json(line)
            if not isinstance(row, dict):
                return None
            event = row.get("data", {})
            if row.get("channel") != "stdout" or not isinstance(event, dict) or terminals:
                return None
            kind, item = event.get("type"), event.get("item", {})
            if kind == "thread.started":
                if started or event.get("thread_id") != candidate["session_id"]:
                    return None
                started = True
            elif not started:
                return None
            elif kind == "turn.started":
                turns += 1
            elif kind == "turn.completed":
                terminals += 1
            elif kind == "error":
                diagnostics += 1
            elif kind in {"item.started", "item.updated", "item.completed"} and isinstance(item, dict):
                tool, identifier = item.get("type"), item.get("id")
                if tool == "error":
                    diagnostics += 1
                    continue
                if tool not in native_adapters._CODEX_TOOLS or not isinstance(identifier, str):
                    return None
                if identifier in tools and tools[identifier] != tool:
                    return None
                tools[identifier] = tool
                if kind == "item.completed":
                    if identifier in completed:
                        return None
                    completed.add(identifier)
            else:
                return None
        if (not started or turns != 1 or terminals != 1 or not diagnostics
                or len(tools) != candidate["tool_calls"] or len(completed) != candidate["tool_results"]
                or set(tools) != completed):
            return None
        return {"sha256": digest.hexdigest(), "terminal": "turn.completed", "terminal_count": terminals,
                "tool_calls": len(tools), "tool_results": len(completed), "diagnostic_count": diagnostics}

    def _native_review_receipt_attestation(self, room_id, candidate):
        # Receipts are auxiliary data, not execution instructions or authority.
        # The host job/claim/cleanup and canonical result are audited separately.
        directory = self.workspace.parent / "native-receipts" / room_id
        matches = []
        try:
            if any(path.is_symlink() for path in (directory, *directory.parents)):
                raise ValueError("unsafe receipt directory")
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                for entry in os.scandir(descriptor):
                    if not entry.name.endswith(".jsonl"):
                        continue
                    try:
                        checked_id(entry.name[:-6])
                    except RoomError:
                        continue
                    before = entry.stat(follow_symlinks=False)
                    if not candidate["claimed_at"] - 1 <= before.st_mtime <= candidate["cleanup_at"] + 1:
                        continue
                    fd = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
                    with os.fdopen(fd, "rb") as stream:
                        before = os.fstat(stream.fileno())
                        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                            raise ValueError("unsafe receipt file")
                        initial = adapters._strict_json(stream.readline())
                        if (not isinstance(initial, dict) or initial.get("data") != {
                                "type": "thread.started", "thread_id": candidate["session_id"]}):
                            continue
                        stream.seek(0)
                        proof = self._native_review_receipt_shape(stream, candidate)
                        after = os.fstat(stream.fileno())
                        if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
                            raise ValueError("receipt changed")
                    if proof:
                        matches.append({**proof, "name": entry.name, "bytes": before.st_size,
                                        "claim_seq": candidate["claim_seq"], "cleanup_seq": candidate["cleanup_seq"]})
            finally:
                os.close(descriptor)
        except (OSError, ValueError, RoomError, KeyError, TypeError, RecursionError):
            raise RoomError("native_recovery_diagnostic_unconfirmed") from None
        if len(matches) != 1:
            raise RoomError("native_recovery_diagnostic_unconfirmed")
        return matches[0]

    def _audit_native_metadata_candidate(self, snapshot, candidate, state, changes):
        """Keep authorized unpublished D; neither import it nor infer its reasons."""
        project = self._project(snapshot["room"]["id"])
        actual, actual_digest = project_state(project)
        binding = candidate["binding"]
        baseline_files = {entry["path"]: entry["sha256"] for entry in state["files"]}
        bound_files = [{"path": path, "sha256": baseline_files[path]} for path in candidate["write_paths"] if path in baseline_files]
        if candidate.get("requires_retained_scope_audit"):
            self._audit_retained_native_scope(project, candidate, state, actual)
        elif (type(binding.get("revision")) is not int
                or actual["revision"] != binding.get("revision") or actual_digest != binding.get("digest")
                or state["revision"] != binding.get("revision") or state["index_sha256"] != binding.get("index_sha256")
                or sorted(bound_files, key=lambda item: item["path"]) != sorted(binding.get("files", []), key=lambda item: item["path"])
                or state.get("conflicts")):
            raise RoomError("native_recovery_binding_changed")
        if (candidate.get("requires_revision_hint_audit")
                and project.index_sha256(binding["revision"]) != binding.get("index_sha256")):
            raise RoomError("native_recovery_binding_changed")
        # An ancestor's frozen grant is audit evidence only. It is never used
        # to commit: the carried task receives fresh grants at its new epoch.
        grants = (candidate["source_ownership_grants"] if candidate.get("recovery_ancestry")
                  else self.store.ownership_grant(candidate["job_id"]))
        for file in project.metadata_for_paths(candidate["write_paths"]):
            if file["owner"] not in {None, candidate["provider"]}:
                grant = grants.get(file["path"], {})
                if (grant.get("old_owner") != file["owner"] or grant.get("sha256") != file["sha256"]
                        or grant.get("revision") != actual["revision"]):
                    raise RoomError("team_scope_conflict")
        changed = {entry["path"] for entry in changes["files"]}
        observation = self._native_metadata_observation(state, changes, candidate["write_paths"],
                                                       set(candidate["write_paths"]) - changed)
        if (candidate.get("inspection_observation") is not None
                and observation["files"] != candidate["inspection_observation"]["files"]):
            raise RoomError("native_recovery_unpublished_changes")
        # The refused reply's record, or what the host wrote to those files since (held_work_merged).
        rejection = next((event["observation"] for event in reversed(snapshot["events"])
                          if event["kind"] == "native_submission_rejected" and event.get("job_id") == candidate["job_id"]
                          or event["kind"] == "held_work_merged" and event.get("source_job_id") == candidate["job_id"]), None)
        if rejection is not None and observation["files"] != rejection["files"]:
            raise RoomError("native_recovery_unpublished_changes")
        # Read again to catch changes during the filesystem audit itself. A
        # dispatch-time check also binds the retained bytes before the new call.
        try:
            repeated = native_workspace.collect_changes(state["project"], state, candidate["write_paths"], resolved_conflicts=[])
        except (native_workspace.NativeWorkspaceError, OSError, ValueError):
            raise RoomError("native_recovery_unpublished_changes") from None
        if repeated != changes:
            raise RoomError("native_recovery_unpublished_changes")
        return observation

    @staticmethod
    def _audit_retained_native_scope(project, candidate, state, actual):
        """A later disjoint commit cannot authorize changes to an old task's S."""
        binding, paths = candidate["binding"], candidate["write_paths"]
        revision = binding.get("revision")
        if (type(revision) is not int or actual["revision"] < revision
                or state["revision"] != actual["revision"]
                or state["index_sha256"] != project.index_sha256(actual["revision"])
                or project.index_sha256(revision) != binding.get("index_sha256")
                or project_state(project, revision)[1] != binding.get("digest")
                or state.get("conflicts")):
            raise RoomError("native_recovery_binding_changed")
        planning = (candidate.get("recovery_ancestry") or {}).get("planning_binding")
        if planning and (actual["revision"] != planning["revision"]
                         or project_state(project, actual["revision"])[1] != planning["digest"]
                         or state["index_sha256"] != planning["index_sha256"]):
            raise RoomError("native_recovery_binding_changed")
        baseline = project.metadata_for_paths(paths, revision=revision)
        expected = [{"path": file["path"], "sha256": file["sha256"]} for file in baseline]
        if sorted(expected, key=lambda file: file["path"]) != sorted(binding.get("files", []), key=lambda file: file["path"]):
            raise RoomError("native_recovery_binding_changed")
        # Inspect each intervening immutable index, including an ABA change.
        # Whole-project revisions may advance for a different owner's paths.
        for version in range(revision + 1, actual["revision"] + 1):
            if project.metadata_for_paths(paths, revision=version) != baseline:
                raise RoomError("native_recovery_binding_changed")
        stored = {file["path"]: file["sha256"] for file in state["files"]}
        if any(stored.get(path) != next((file["sha256"] for file in baseline if file["path"] == path), None)
               for path in paths):
            raise RoomError("native_recovery_binding_changed")

    @staticmethod
    def _legacy_native_receipt_matches(content, candidate):
        """Inspect only protocol labels and tool pairing, never tool instructions."""
        try:
            rows = [adapters._strict_json(line) for line in content.splitlines()]
            data = [row["data"] for row in rows if isinstance(row, dict) and row.get("channel") == "stdout"]
            if (len(data) != len(rows) or not data
                    or data[0] != {"type": "system", "subtype": "init", "session_id": candidate["session_id"]}
                    or data[-1] != {"type": "native_protocol_diagnostic", "event_type": "system",
                                    "event_subtype": "background_tasks_changed"}):
                return False
            calls, results = set(), set()
            for event in data[1:-1]:
                if not isinstance(event, dict):
                    return False
                if event.get("type") == "tool_progress":
                    continue
                kind = event.get("type")
                blocks = event.get("message", {}).get("content")
                if kind not in {"assistant", "user"} or not isinstance(blocks, list):
                    return False
                for block in blocks:
                    if not isinstance(block, dict):
                        return False
                    if kind == "assistant":
                        tool = block.get("id")
                        if block.get("type") != "tool_use" or not isinstance(tool, str) or not tool or tool in calls:
                            return False
                        calls.add(tool)
                    else:
                        tool = block.get("tool_use_id")
                        if block.get("type") != "tool_result" or tool not in calls or tool in results:
                            return False
                        results.add(tool)
            return len(calls) == candidate["tool_calls"] and len(results) == candidate["tool_results"]
        except (ValueError, UnicodeError, KeyError, TypeError, AttributeError, RecursionError):
            return False

    def _legacy_native_recovery_attestation(self, room_id, candidate):
        """Auxiliary evidence for an explicit new attempt, not an effects guarantee.

        Full Access tools can alter these files. The independent cleanup and
        exact published-tree gates remain mandatory, and the old error stays.
        """
        directory = self.workspace.parent / "native-receipts" / room_id
        matches = []
        try:
            if directory.is_symlink() or any(parent.is_symlink() for parent in directory.parents):
                raise ValueError("receipt directory is not a regular directory")
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                names = os.listdir(descriptor)
                for name in sorted(names):
                    if not name.endswith(".jsonl"):
                        continue
                    try:
                        checked_id(name[:-6])
                    except RoomError:
                        continue
                    file_descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
                    with os.fdopen(file_descriptor, "rb") as stream:
                        before = os.fstat(stream.fileno())
                        if not stat.S_ISREG(before.st_mode):
                            raise ValueError("receipt is not a regular file")
                        content = stream.read()
                        after = os.fstat(stream.fileno())
                        if (len(content) != before.st_size
                                or (before.st_ino, before.st_size, before.st_mtime_ns) !=
                                   (after.st_ino, after.st_size, after.st_mtime_ns)):
                            raise ValueError("receipt changed during recovery inspection")
                    if self._legacy_native_receipt_matches(content, candidate):
                        matches.append(hashlib.sha256(content).hexdigest())
            finally:
                os.close(descriptor)
        except (OSError, ValueError):
            raise RoomError("native_recovery_diagnostic_unconfirmed") from None
        if len(matches) != 1:
            raise RoomError("native_recovery_diagnostic_unconfirmed")
        return {key: candidate[key] for key in ("job_id", "run_id", "provider")} | {
            "event_type": "system", "event_subtype": "background_tasks_changed", "receipt_sha256": matches[0],
            "auxiliary_only": True, "external_effects_unconfirmed": True}

    def _bootstrap_native_handoff(self, room_id, source_room_id, revision, cancelled):
        """Three-way safe D changes become the shared baseline before first sync."""
        import shutil
        root = self.workspace.parent / "native-bootstrap" / room_id
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        target, old = self._project(room_id), self._project(source_room_id)
        try:
            source = target.materialize_snapshot(root / "source", cancelled=cancelled)
            baseline = old.materialize_snapshot(root / "baseline", 1, cancelled=cancelled)
            previous = old.materialize_snapshot(root / "previous", revision, cancelled=cancelled)
            source_files = {file["path"]: file for file in source["files"]}
            known_owners = {file["path"]: {"owner": file["owner"], "sha256": source_files[file["path"]]["sha256"]}
                            for file in project_metadata(old, revision)["files"]
                            if file["owner"] is not None and file["path"] in source_files}
            if known_owners:
                target.assign_baseline_owners(known_owners, allowed_owners=self.store.member_ids(room_id))
            merged = native_workspace.prepare_workspace(root / "merged", root / "source", source,
                baseline_directory=root / "baseline", baseline_manifest=baseline,
                candidate_directory=root / "previous", candidate_manifest=previous, cancelled=cancelled,
                baseline_packs=self._baseline_packs(room_id))
            owners = {}
            for offset in range(0, len(merged["carried_paths"]), 16):
                for file in old.files_for_paths(merged["carried_paths"][offset:offset + 16], revision=revision):
                    if file["owner"] not in self.store.member_ids(room_id):
                        raise RoomError("native_path_not_owned")
                    owners.setdefault(file["owner"], []).append({"path": file["path"], "content": file["content"],
                        "previous_sha256": source_files.get(file["path"], {}).get("sha256")})
            for provider, files in owners.items():
                for offset in range(0, len(files), 16):
                    target.apply(provider, "native-handoff-" + provider + "-" + str(offset), project_metadata(target)["revision"],
                                 files[offset:offset + 16], content=False)
            current, digest = project_state(target)
            paths = sorted({path for task in self.store.snapshot(source_room_id)["team"]["tasks"] for path in task["write_paths"]})
            actual = [file for offset in range(0, len(paths), 16) for file in target.metadata_for_paths(paths[offset:offset + 16])]
            return {"revision": current["revision"], "digest": digest, "files": actual}
        finally:
            shutil.rmtree(root)

    async def _create_room(self, goal, target, request_id, *, source="user", mode="text",
                           participants=None, project_id=None, artifact_seed=None,
                           artifact_origin=None, collaboration=False, work_mode=None, runtime_settings=None, execution_policy=None, defer_start=False):
        self._available()
        self._sync_partners()
        if mode == "native_project":
            selected = participants if isinstance(participants, list) else list(self.store.agents) if participants is None else []
            for member in selected:
                spec = self.registry.get(member)
                if not native_spec_supported(spec):
                    raise RoomError("native_adapter_unsupported")
        goal = _visible(checked_message(goal))
        if project_id is not None and not self.store.creation_request_seen(
                goal, target, request_id, source=source, mode=mode, participants=participants,
                project_id=project_id, artifact_origin=artifact_origin,
                collaboration=collaboration, work_mode=work_mode, runtime_settings=runtime_settings, execution_policy=execution_policy):
            # An inactive registration cannot create even a failed room. Existing
            # frozen rooms never consult this mutable source registration again.
            if self.store.project_deletion_pending(project_id):
                raise RoomError("project_deletion_pending")
            self.catalog.get(project_id)
        if not self.store.creation_request_seen(goal, target, request_id, source=source, mode=mode,
                participants=participants, project_id=project_id, artifact_origin=artifact_origin,
                collaboration=collaboration, work_mode=work_mode, runtime_settings=runtime_settings, execution_policy=execution_policy):
            self._checked_runtime_settings(runtime_settings, participants if participants is not None else list(self.store.agents), work_mode)
            quota_blocked = await self._guard_objective_availability(participants if participants is not None else list(self.store.agents), execution_policy)
        else:
            quota_blocked = []
        room_id, fresh = self.store.create_room(goal, target, request_id, source=source, mode=mode,
                                                participants=participants, project_id=project_id,
                                                artifact_origin=artifact_origin, collaboration=collaboration, work_mode=work_mode, runtime_settings=runtime_settings, execution_policy=execution_policy)
        if fresh:
            if mode in PROJECT_MODES:
                try:
                    project = self._project(room_id, create=True)
                    if mode in {"project_folder", "native_project"}:
                        metadata = self.catalog.get(project_id)
                        if metadata.get("selection_kind") != "folder":
                            raise ProjectCatalogError("invalid_project_request")
                        stop = threading.Event()
                        capture = asyncio.create_task(asyncio.to_thread(project.seed_folder, metadata, cancelled=stop.is_set))
                        self._captures[room_id] = (capture, stop)
                        try:
                            await asyncio.wait({capture})
                            capture.result()
                        except asyncio.CancelledError:
                            stop.set()
                            await asyncio.wait({capture})
                            if not capture.cancelled():
                                capture.exception()
                            self.store.request_stop(room_id, "project_capture_cancelled")
                            self.store.finish_stop(room_id, confirmed=True)
                            raise
                        finally:
                            self._captures.pop(room_id, None)
                    elif mode == "project_files":
                        seed_owner = self.store.snapshot(room_id, events=False)["team"]["plan_author"] if collaboration or execution_policy is not None else target
                        project.seed(self.catalog.capture(project_id), seed_owner)
                    elif artifact_seed is not None:
                        project.seed_python(artifact_seed,
                                            source_room_id=artifact_origin["room_id"],
                                            allowed_owners=participants)
                except (ProjectWorkspaceError, ProjectCatalogError) as error:
                    self.store.request_stop(room_id, error.code)
                    self.store.finish_stop(room_id, confirmed=True,
                        final_status=("unknown" if error.code == "project_commit_unconfirmed" else
                                      "cancelled" if error.code == "project_capture_cancelled" else "failed"))
                    if mode in {"project_folder", "native_project"} and error.code in {
                            "project_capture_limit", "project_source_changed", "project_capture_cancelled",
                            "project_file_unavailable", "project_unsafe_path"}:
                        raise RoomError(error.code) from None
                    # Room/request metadata already exists. The caller must
                    # inspect or reuse the same ID, never treat this as no-op.
                    raise RoomError("project_initialization_unconfirmed") from None
                except Exception:
                    # Unexpected preparation errors must not leave runnable
                    # queued jobs pointing at an empty or incomplete project.
                    self.store.request_stop(room_id, "project_initialization_unconfirmed")
                    self.store.finish_stop(room_id, confirmed=True, final_status="unknown")
                    raise RoomError("project_initialization_unconfirmed") from None
            if mode == "python_sandbox" and not read_only(work_mode, self.store.snapshot(room_id, events=False)["room"].get("runtime_settings")) and not (await self._execution_ready())["available"]:
                self.store.request_stop(room_id, "execution_unavailable")
                self.store.finish_stop(room_id, confirmed=True, final_status="failed")
                raise RoomError("execution_initialization_unconfirmed")
            for member in quota_blocked:
                self._retire_quota(room_id, member, "agent_quota_exhausted")
            if not defer_start:
                self._wake(room_id)
        return self._snapshot(room_id)

    async def phase_checkpoint(self, room_id):
        """Observe a quiescent artifact stage; this does not certify its output.

        Called by the explicit local trial controller on the service event loop.
        No HTTP or MCP endpoint accepts artifact origins or arbitrary snapshots.
        """
        self._available()
        snapshot = self._snapshot(room_id)
        room_id = snapshot["room"]["id"]
        active = any(room == room_id and not task.done()
                     for (room, _), task in self._workers.items())
        execution = self._executions.get(room_id)
        active = active or (execution is not None and not execution.done())
        settled = (not active and snapshot["room"]["status"] == "completed"
                   and not any(job["status"] in {"queued", "working"} for job in snapshot["jobs"])
                   and not any(item["status"] in {"queued", "working"} for item in snapshot["executions"]))
        digest = None
        if (settled and snapshot["room"]["mode"] in {"python_artifacts", "python_sandbox"}
                and snapshot.get("project", {}).get("available") is True):
            artifact = self._project(room_id).snapshot()
            digest = _project_digest(artifact)
        return {"settled": settled, "snapshot": snapshot, "project_digest": digest}

    async def create_artifact_phase(self, goal, target, request_id, participants, *,
                                    source_room_id=None, source_revision=None,
                                    source_digest=None):
        """Start an explicitly bounded trial stage from a confirmed local version.

        This internal entry point preserves the ordinary eight-call/15-minute
        room bounds. The outer trial owns its aggregate limits and journal.
        """
        self._available()
        if (not isinstance(participants, list) or len(participants) < 2
                or any(not safe_agent_id(item) for item in participants)
                or len(set(participants)) != len(participants)):
            raise RoomError("invalid_participants")
        self._sync_partners()
        origin = artifact = None
        supplied = (source_room_id is not None, source_revision is not None,
                    source_digest is not None)
        if any(supplied):
            if (not all(supplied) or type(source_revision) is not int or source_revision < 1
                    or not isinstance(source_digest, str)
                    or re.fullmatch(r"[0-9a-f]{64}", source_digest) is None):
                raise RoomError("invalid_project_request")
            checkpoint = await self.phase_checkpoint(source_room_id)
            previous = checkpoint["snapshot"]
            self.store._require_active(previous["room"])
            source_room_id = previous["room"]["id"]
            if (not checkpoint["settled"] or previous["room"]["mode"] != "python_sandbox"
                    or checkpoint["project_digest"] != source_digest
                    or previous.get("project", {}).get("revision") != source_revision):
                raise RoomError("phase_source_unconfirmed")
            members = {member["id"]: member for member in previous["members"]}
            if set(participants) != set(members):
                raise RoomError("invalid_participants")
            for member_id in participants:
                spec = self.registry.get(member_id)
                if (spec is None or members[member_id]["adapter"] != spec.adapter
                        or members[member_id].get("identity_uncertain")):
                    raise RoomError("phase_source_unconfirmed")
            artifact = self._project(source_room_id).snapshot(revision=source_revision)
            if not artifact["files"] or _project_digest(artifact) != source_digest:
                raise RoomError("phase_source_unconfirmed")
            origin = {"room_id": source_room_id, "revision": source_revision,
                      "sha256": source_digest}
        return await self._create_room(goal, target, request_id, mode="python_sandbox",
                                       participants=participants, artifact_seed=artifact,
                                       artifact_origin=origin)

    def _outbox_scope(self, scope):
        if self._closed:
            raise RoomError("service_stopping")
        if scope != self.user_outbox_scope:
            raise RoomError("outbox_scope_conflict")

    @staticmethod
    def _outbox_request_key(request_id):
        return hashlib.sha256(checked_text(request_id, 512).encode()).hexdigest()

    def _outbox_parameters(self, kind, room_id, body):
        """Use original receipt syntax; never consult current model/agent options."""
        binding = {key: body.get(key) for key in ("run_id", "revision", "digest")}
        text = _visible(checked_message(body["text"])) if "text" in body else None
        if kind == "create":
            return self.store._creation_parameters(_visible(checked_message(body["goal"])), body["target"],
                **{key: body[key] for key in ("mode", "participants", "project_id", "collaboration", "work_mode", "runtime_settings", "execution_policy") if key in body})
        if kind == "message":
            return self._message_request_identity(room_id, text, body["target"],
                **{key: body[key] for key in ("intent", "binding", "work_mode", "runtime_settings") if key in body})
        if kind == "invite":
            return self.store.invitation_parameters(room_id, body["participants"])
        if kind in {"run", "suggested"}:
            return self.store._run_parameters(room_id, text, body["target"], body["run_id"], body["revision"], body["digest"], body["retry"], "user",
                **{key: body[key] for key in ("work_mode", "runtime_settings", "execution_policy") if key in body})
        if kind == "accept":
            return ["accept", room_id, body["run_id"], body["revision"], body["digest"]]
        if kind == "fork":
            snapshot = self.store.snapshot(room_id)
            source = next((run for run in snapshot["runs"] if run["id"] == body["run_id"]), None)
            options = {"mode": snapshot["room"]["mode"], "participants": [member["id"] for member in snapshot["members"]],
                "artifact_origin": {"room_id": room_id, "run_id": body["run_id"], "revision": body["revision"], "sha256": body["digest"]},
                "collaboration": True}
            if source and source["work_mode"] != "legacy":
                options["work_mode"] = source["work_mode"]
            return self.store._creation_parameters(text, body["target"], **options)
        parameters = [body["objective_id"]] if kind in {"pause", "resume"} else [binding]
        action = _OUTBOX_ROUTES[kind]
        if kind == "answer":
            parameters.extend([body["objective_id"], text])
        if kind in {"native_handoff", "objective", "restart"}:
            from .execution_policy import normalized_policy, ExecutionPolicyError
            try:
                policy = normalized_policy(body["execution_policy"])
            except ExecutionPolicyError:
                raise RoomError("invalid_execution_policy") from None
            if policy is None:
                raise RoomError("invalid_execution_policy")
            parameters.append(policy)
        if kind == "native_handoff":
            parameters.append(body["runtime_settings"])
        if kind == "native_recovery" and "user_message" in body:
            parameters.append(_visible(checked_message(body["user_message"])))
        return [action, room_id, *parameters]

    async def stage_outbox(self, scope, request_id, kind, room_id, body, *, instance_id, legacy_unknown=False, source_seq=None):
        self._outbox_scope(scope)
        if type(legacy_unknown) is not bool:
            raise RoomError("invalid_request")
        if source_seq is not None and (type(source_seq) is not int or not 0 <= source_seq <= 9223372036854775807):
            raise RoomError("invalid_request")
        if room_id is None and source_seq is not None:
            raise RoomError("invalid_request")
        _outbox_body(kind, room_id, request_id, body)
        fingerprint = self.store.outbox_fingerprint(kind, room_id, body)
        key = self._outbox_request_key(request_id)
        prior = self.store.existing_outbox(scope, request_id, fingerprint, instance_id=instance_id, active=key in self._outbox_submissions)
        if prior is not None:
            return prior
        parameters = self._outbox_parameters(kind, room_id, body)
        return self.store.stage_outbox(scope, request_id, kind, room_id, body, parameters, instance_id,
            legacy_unknown=legacy_unknown or room_id is not None and source_seq is None, source_seq=source_seq)

    async def list_outbox(self, scope, *, instance_id, **cursor):
        self._outbox_scope(scope)
        return self.store.list_outbox(scope, instance_id=instance_id, active_ids=self._outbox_submissions, **cursor)

    async def read_outbox(self, scope, request_id, *, instance_id):
        self._outbox_scope(scope)
        return self.store.read_outbox(scope, request_id, instance_id=instance_id,
                                      active=self._outbox_request_key(request_id) in self._outbox_submissions)

    async def retire_outbox(self, scope, request_id, fingerprint, disposition, *, instance_id):
        self._outbox_scope(scope)
        return self.store.retire_outbox(scope, request_id, fingerprint, disposition, instance_id=instance_id,
                                        active=self._outbox_request_key(request_id) in self._outbox_submissions)

    def begin_outbox_submission(self, scope, path, body, *, instance_id):
        self._outbox_scope(scope)
        if not isinstance(body, dict) or "request_id" not in body:
            raise RoomError("invalid_request")
        request_id = body["request_id"]
        key = self._outbox_request_key(request_id)
        if key in self._outbox_submissions:
            raise RoomError("outbox_in_flight")
        item = self.store.read_outbox(scope, request_id, instance_id=instance_id)["outbox"]
        expected_path = "/api/rooms" if item["kind"] == "create" else f"/api/rooms/{item['room_id']}/{_OUTBOX_ROUTES[item['kind']]}"
        if path != expected_path or self.store.outbox_fingerprint(item["kind"], item["room_id"], body) != item["fingerprint"]:
            raise RoomError("request_conflict")
        if item["delivery"]["state"] == "received":
            return {"request_id": request_id, "ack": self.store.outbox_received_ack(item["delivery"]["result_room_id"], request_id)}
        self.store.begin_outbox_submission(scope, request_id, instance_id)
        self._outbox_submissions.add(key)
        return {"request_id": request_id, "key": key}

    def finish_outbox_submission(self, submission):
        if submission and "key" in submission:
            self._outbox_submissions.discard(submission["key"])
            self.store.end_outbox_preparation(submission["request_id"])

    @staticmethod
    def _room_work_activity(snapshot, roles):
        current = snapshot.get("current_run")
        jobs = [job for job in snapshot["jobs"] if current is None
                or roles.get(job["id"], {}).get("run_id") == current["id"]]
        working = sum(job["status"] == "working" for job in jobs)
        queued = sum(job["status"] == "queued" for job in jobs)
        executions = [execution for execution in snapshot.get("executions", [])
                      if execution.get("team_run_id") == (current["id"] if current else None)]
        has_work = working or any(execution["status"] == "working" for execution in executions)
        has_queue = queued or any(execution["status"] == "queued" for execution in executions)
        room, objective, team = snapshot["room"], snapshot.get("objective") or {}, snapshot.get("team") or {}
        inactive = (room["lifecycle_state"] != "active"
                    or room["status"] in {"unknown", "cancelled", "interrupted", "failed", "completed", "accepted", "needs_user"}
                    or objective.get("status") in {"complete", "needs_user", "stopped", "interrupted"}
                    or team.get("phase") in {"unknown", "cancelled", "stopped", "interrupted"})
        pausing = (room["status"] == "paused" or objective.get("status") == "paused"
                   or objective.get("pause_requested") is True)
        state = "idle"
        if not inactive:
            if has_work:
                state = "working"
            elif has_queue and not pausing:
                state = "queued"
        # A pause the user already took back finishes its call and carries on; it is not draining.
        cancelled = objective.get("resume_requested") is True
        return {"state": state, "working_jobs": working, "queued_jobs": queued,
                "draining": state == "working" and pausing and not cancelled}

    async def list_rooms(self, *, compact=False):
        self._available()
        started, trace = time.perf_counter(), _ReadTrace()
        result = self.store.list_rooms()
        trace.lap("store")
        rows = trace.notes["rows"] = {}
        gone = set()
        for room in result["rooms"]:
            operations = self.store.lifecycle_operations(room_id=room["id"])
            room["lifecycle_operation"] = operations[-1] if operations else None
            if operations and operations[-1]["action"] == "remove" and operations[-1]["status"] != "completed":
                room.update(lifecycle_can_change=operations[-1]["status"] != "pending", lifecycle_blocked_reason=None)
                room["work_activity"] = self._room_work_activity(self.store.snapshot(room["id"], events=False),
                                                                 self.store.job_roles(room["id"]))
                trace.lap(room["id"][:8])
                continue
            reason = self._room_lifecycle_reason(room["id"])
            room.update(lifecycle_can_change=reason is None, lifecycle_blocked_reason=reason)
            def listed(trace, room_id=room["id"], collaborates=bool(room.get("collaboration"))):
                if not collaborates:
                    return {"work_activity": self._room_work_activity(self.store.snapshot(room_id, events=False),
                                                                      self.store.job_roles(room_id))}
                snapshot = self._snapshot(room_id, list_view=True, trace=trace)
                fields = {"outcome_state": snapshot["collaboration"]["outcome"]["state"],
                          "stop_kind": self._listed_stop_kind(snapshot)}
                if snapshot.get("objective"):
                    fields["objective_status"] = snapshot["objective"]["status"]
                    # Without these the list took a pause still finishing its call for a stopped room.
                    fields["objective_pause_requested"] = snapshot["objective"]["pause_requested"]
                    fields["objective_resume_requested"] = snapshot["objective"]["resume_requested"]
                    fields["objective_id"] = snapshot["objective"]["id"]
                    fields["objective_goal"] = snapshot["objective"]["original_goal"]
                fields["work_activity"] = snapshot["room"]["work_activity"]
                return fields
            row = _ReadTrace()
            # One row at a time: the rows computed for this list never compete
            # with each other, or with the thread that answers, for the interpreter.
            try:
                fields, note = await self._display_read("listed", room["id"], listed,
                                                        min_cost=min(_LISTED_REUSE_MIN_COST, _DISPLAY_REUSE_MIN_COST), trace=row)
            except RoomError as error:
                if error.code != "room_not_found":
                    raise
                gone.add(room["id"])   # Removed while the list waited for another row.
                continue
            finally:
                trace.waited += row.waited
                trace.lap(room["id"][:8])  # which room the list spent its time on
            room.update(fields)
            if note["read"] == "computed" and row.phases:
                note["phases_ms"] = _phases_ms(row)   # where the row's own computation spent its time
            rows[room["id"][:8]] = note
        if gone:
            result["rooms"] = [room for room in result["rooms"] if room["id"] not in gone]
        trace.counts["rooms"] = len(result["rooms"])
        self._note_slow_read("list", None, started, False, trace)
        result["lifecycle_operations"] = self.store.lifecycle_operations()
        return room_projection.compact_rooms(result) if compact else result

    async def read_room(self, room_id):
        self._available()
        started, trace = time.perf_counter(), _ReadTrace()
        snapshot = self._snapshot(room_id, poll=True, trace=trace)
        trace.sizes(snapshot)
        self._note_slow_read("room", room_id, started, False, trace)
        return snapshot

    async def read_native_changes(self, room_id, *, workspace_id, path):
        if self._closed:
            raise RoomError("service_stopping")
        return await asyncio.to_thread(self._native_change_preview, room_id, workspace_id, path)

    def _native_change_preview(self, room_id, workspace_id, path):
        if not safe_member_id(workspace_id):
            raise RoomError("invalid_native_change_workspace")
        room = self.store.snapshot(room_id, events=False)["room"]
        if room["mode"] != "native_project":
            raise RoomError("native_change_not_found")
        manifest = self.store.native_workspace(room_id, workspace_id)
        if not isinstance(manifest, dict):
            raise RoomError("native_change_not_found")
        try:
            private = native_workspace.change_preview(manifest, path)
        except native_workspace.NativeWorkspaceError as error:
            code = {"invalid_native_path": "invalid_native_change_path",
                    "native_change_not_found": "native_change_not_found",
                    "native_change_path_refused": "native_change_path_refused"}.get(error.code)
            if code:
                raise RoomError(code) from None
            raise RoomError("native_change_unavailable") from None
        canonical = native_workspace.unavailable_preview("unreadable")
        try:
            workspace = self._project(room_id)
            with workspace.verified_file(path) as (stream, metadata):
                canonical = native_workspace.preview_stream(stream, metadata["sha256"], metadata["bytes"],
                                                            text_hint=metadata["text"])
        except ProjectWorkspaceError as error:
            canonical = (native_workspace.unavailable_preview("not_present", exists=False)
                         if error.code == "project_file_unavailable" else native_workspace.unavailable_preview("unreadable"))
        except (OSError, KeyError):
            canonical = native_workspace.unavailable_preview("unreadable")
        known = all(side["available"] or side["exists"] is False for side in (canonical, private))
        aligned = (canonical["exists"] is False and private["exists"] is False
                   or canonical["available"] and private["available"] and canonical["sha256"] == private["sha256"])
        return {"projection": "native_change_preview_v1", "workspace_id": workspace_id,
                "provider": partner_of(workspace_id), "path": path, "read_only": True,
                "state": ("aligned" if aligned else "different") if known else "unavailable",
                "canonical": canonical, "private": private}

    def display_changed(self, room_id=None):
        """Something acted on a room (or, with no room, on anything): the next
        display read computes afresh. No computation that began before this is
        kept, or shared with a read that arrives after it (see _display_read)."""
        with self._display_lock:
            self._display_epoch += 1
            for key in [key for key in self._display_reads if room_id is None or key[1] == room_id]:
                del self._display_reads[key]
                self._display_dropped[key] = "cleared"
            if len(self._display_dropped) > 256:
                self._display_dropped.clear()

    def display_expired(self):
        """Something no kept display read can see was read again (partners'
        availability): each answers once more with its last value and is
        computed again on a thread, as at its expiry. A computation already
        running when this was called is kept as already expired."""
        now = time.monotonic()
        with self._display_lock:
            self._display_aged += 1
            for key, (version, expires, value) in list(self._display_reads.items()):
                if expires > now:
                    self._display_reads[key] = (version, now, value)

    @staticmethod
    def _display_expiry(cost):
        return min(_DISPLAY_REUSE_MAX_SECONDS, max(_DISPLAY_REUSE_MIN_SECONDS, 10 * cost))

    async def _display_read(self, name, room_id, compute, *, min_cost=None, trace=None):
        """A display read of a long room, reused while the room stands still.
        compute(trace) computes it, on another thread. Returns (value, note),
        note as _display_note makes it.

        The window polls every few seconds, and a long room's state takes
        seconds to project, so polling alone kept the one loop every request
        shares too busy to take a message. An answer is reused only when it was
        slow to compute, nothing but a call's progress stream has been written
        to the room since, no request has acted on anything, and it is still
        young. What none of those can see (the clock, a partner's availability,
        files a partner edits) shows when it expires: a read then answers with
        the last value, as _recovery_display does, and the value is computed
        again on a thread, so the read after it shows what that found.

        Something recorded in the room, or a request that acted, is read afresh
        at once: the read waits for a computation on a thread while the loop
        answers other requests. When only something recorded moved the room
        under a value it kept, it waits _DISPLAY_FRESH_WAIT_SECONDS at most and
        then answers with that value; while a computation from before it runs,
        it answers with that value at once. One (read, room) is computed by one thread at a
        time. A read shares a computation already running only if it began
        after the read arrived, or with no request acting since and either from
        the same room version (the value it would otherwise have reused) or
        while there is no older value to show (the first read after a start,
        see _keep_state_warm); otherwise it waits for that one to end and
        starts its own. What a computation finds
        is kept only if no request acted while it ran, dated by the room's
        version from before it began. Actions never read through here."""
        key = (name, room_id)
        threshold = _DISPLAY_REUSE_MIN_COST if min_cost is None else min_cost
        trace = trace if trace is not None else _ReadTrace()
        arrived = next(self._display_order)
        version, epoch = self.store.structural_versions.get(room_id, 0), self._display_epoch
        now = time.monotonic()
        with self._display_lock:
            cached = self._display_reads.get(key)
            if cached is None:
                why = self._display_dropped.get(key, "uncached")
            elif cached[0] != version:
                why = "version"
            elif now < cached[1]:
                return cached[2], _display_note("reused")
            elif now < cached[1] + _DISPLAY_STALE_SECONDS and not self._closed:
                why = None
            else:
                why = "expired"
        if why is None:
            if key in self._display_flights or self._display_start(key, compute, threshold, background=True):
                return cached[2], _display_note("stale")
            why = "expired"   # No thread to be had: computed here.
        # What the room showed before it moved under the kept value; nothing is kept after a request acted.
        fallback = cached[2] if cached is not None and why in {"version", "expired"} else None
        deadline = now + _DISPLAY_FRESH_WAIT_SECONDS
        while True:
            if self._closed:
                raise RoomError("service_stopping")
            flight, joined = self._display_flights.get(key), True
            if flight is None:
                flight, joined = self._display_start(key, compute, threshold, trace=trace), False
                if flight is None:
                    break   # No thread to be had: computed here.
            elif not (flight.order > arrived or flight.epoch == epoch and (flight.version == version or fallback is None)):
                if fallback is not None:
                    # Already computing what came after the kept value: show that value until it is done.
                    return fallback, _display_note("stale")
                # It began before this read, from what has moved since: let it end, then compute afresh.
                await self._display_wait(flight, trace, settled=True)
                continue
            if fallback is not None and not await self._display_ready(flight, trace, deadline - time.monotonic()):
                return fallback, _display_note("stale")
            try:
                value = await self._display_wait(flight, trace)
            except RoomError as error:
                if error.code == "service_stopping" or not self._display_moved(flight, room_id):
                    raise
                break   # The room moved under it: compute it here, where nothing moves.
            except Exception:
                if self._closed or not self._display_moved(flight, room_id):
                    raise
                break
            return value, _display_note(why, flight, joined=joined)
        trace.phases.clear()
        trace.restart()
        return self._display_in_place(key, compute, threshold, trace), _display_note(why)

    def _display_moved(self, flight, room_id):
        """Whether the room or anything a request acted on moved since this computation began."""
        return (self.store.structural_versions.get(room_id, 0) != flight.version
                or self._display_epoch != flight.epoch)

    def _display_start(self, key, compute, threshold, *, trace=None, background=False):
        """Begin computing one display read on its own thread (see
        _display_read), or None when no thread can be had. A background one
        refreshes an expired value that reads keep answering with meanwhile."""
        name, room_id = key
        loop = asyncio.get_running_loop()
        flight = _DisplayFlight(next(self._display_order), self.store.structural_versions.get(room_id, 0),
                                self._display_epoch, self._display_aged, background, loop.create_future(),
                                trace if trace is not None else _ReadTrace())
        self._display_flights[key] = flight
        try:
            threading.Thread(target=self._display_compute, args=(loop, key, flight, compute, threshold),
                             daemon=True, name="display-" + name).start()
        except RuntimeError:
            del self._display_flights[key]
            return None
        return flight

    def _display_compute(self, loop, key, flight, compute, threshold):
        """The thread of one _DisplayFlight: compute, then hand the outcome to
        the loop. Nothing it meets is raised here. A background refresh waits
        for its turn (_DISPLAY_REFRESHES_AT_ONCE), unless a read is waiting for it."""
        name, room_id = key
        turn = False
        if flight.background:
            with self._display_turns:
                while not (flight.urgent or self._closed) and self._display_refreshes >= _DISPLAY_REFRESHES_AT_ONCE:
                    self._display_turns.wait()
                if not (flight.urgent or self._closed):
                    self._display_refreshes += 1
                    turn = True
        started = time.perf_counter()
        try:
            if self._closed:
                raise RoomError("service_stopping")
            flight.trace.restart()
            outcome = (compute(flight.trace), None)
        except BaseException as error:
            outcome = (None, error if isinstance(error, Exception) else RoomError("operation_failed"))
        finally:
            flight.spent = time.perf_counter() - started
            if turn:
                with self._display_turns:
                    self._display_refreshes -= 1
                    self._display_turns.notify_all()
        if flight.background:
            self._note_slow_read(name + "_refresh", room_id, started, False, flight.trace, loop_ms=0)
        try:
            loop.call_soon_threadsafe(self._display_landed, key, flight, threshold, outcome)
        except RuntimeError:
            pass   # The loop has closed: nobody is left to tell.

    def _display_landed(self, key, flight, threshold, outcome):
        """On the loop: a _DisplayFlight ended. What it found is kept unless the
        service closed or a request acted while it ran (see display_changed),
        and kept as already expired if display_expired was called meanwhile.
        A background refresh that failed drops what reads were shown, so the
        next read computes afresh."""
        value, error = outcome
        if self._display_flights.get(key) is flight:
            del self._display_flights[key]
        if error is None:
            self._display_keep(key, threshold, value, flight.spent, flight.version, flight.epoch, flight.aged)
        else:
            with self._display_lock:
                if flight.background and not self._closed and flight.epoch == self._display_epoch:
                    self._display_reads.pop(key, None)
                    self._display_dropped[key] = "failed"
        if not flight.future.done():   # Shutdown settles every flight at once.
            if error is None:
                flight.future.set_result(value)
            else:
                flight.future.set_exception(error)
                flight.future.exception()   # A refresh nobody waits for fails quietly.

    def _display_keep(self, key, threshold, value, spent, version, epoch, aged):
        with self._display_lock:
            if self._closed:
                return
            if epoch != self._display_epoch:
                if key not in self._display_reads:   # else one begun since kept its own
                    self._display_dropped[key] = "cleared"
                return
            if spent >= threshold:
                if len(self._display_reads) >= 64:
                    self._display_reads.clear()
                now = time.monotonic()
                self._display_reads[key] = (version, now if aged != self._display_aged else now + self._display_expiry(spent),
                                            value)
                self._display_dropped.pop(key, None)
            else:
                self._display_reads.pop(key, None)
                self._display_dropped[key] = "cheap"

    async def _display_ready(self, flight, trace, seconds):
        """Whether this computation ends within seconds; it goes on either way."""
        if not flight.urgent:
            with self._display_turns:   # a refresh waiting for its turn computes now
                flight.urgent = True
                self._display_turns.notify_all()
        started = time.perf_counter()
        try:
            if seconds > 0:
                await asyncio.wait({flight.future}, timeout=seconds)
            return flight.future.done()
        finally:
            trace.waited += time.perf_counter() - started

    async def _display_wait(self, flight, trace, *, settled=False):
        """Wait for a computation on its thread without holding the loop, and
        charge the wait to trace.waited. settled: only for it to end, whatever
        it found. Leaving early (a request given up) leaves it running."""
        if not flight.urgent:
            with self._display_turns:   # a refresh waiting for its turn computes now
                flight.urgent = True
                self._display_turns.notify_all()
        started = time.perf_counter()
        try:
            if settled:
                await asyncio.wait({flight.future})
                return None
            return await asyncio.shield(flight.future)
        finally:
            trace.waited += time.perf_counter() - started

    def _display_in_place(self, key, compute, threshold, trace):
        """Compute one display read on the thread that answers, as every read
        once was: when no thread can be had, or when a computation on one
        failed while the room moved under it."""
        version, epoch, aged = self.store.structural_versions.get(key[1], 0), self._display_epoch, self._display_aged
        started = time.perf_counter()
        value = compute(trace)
        self._display_keep(key, threshold, value, time.perf_counter() - started, version, epoch, aged)
        return value

    def _state_compute(self, room_id):
        def compute(trace):
            snapshot = self._snapshot(room_id, poll=True, metadata_only=True, trace=trace)
            trace.sizes(snapshot)
            # However long the room has run, its state is returned whole: a size
            # limit here would leave a long room impossible to open.
            projected = room_projection.room_state(snapshot, self.store.job_roles(room_id), self._native_permission)
            trace.lap("projection")
            return projected
        return compute

    def _keep_state_warm(self, room_id):
        """Compute a room's state on a thread when nothing of it is kept. Never raises.

        A read waits _DISPLAY_FRESH_WAIT_SECONDS at most only when it has an
        older value to show meanwhile. The first read of a room after a start
        has none: on a loaded machine it waited 19-32 s for the state to be
        computed and the window showed "this read timed out" (2027-01-01). A
        call starting or followed again computes it first, so the window finds
        a value, or a computation to share, when it is opened.
        """
        key = ("state", room_id)
        try:
            with self._display_lock:
                if key in self._display_reads:
                    return
            if key not in self._display_flights and not self._closed:
                self._display_start(key, self._state_compute(room_id), _DISPLAY_REUSE_MIN_COST, background=True)
        except Exception:
            pass

    async def read_room_state(self, room_id):
        self._available()
        started, trace = time.perf_counter(), _ReadTrace()
        state, note = await self._display_read("state", room_id, self._state_compute(room_id), trace=trace)
        reused = note["read"] in {"reused", "stale"}
        if reused:
            # The timeline is read separately and stays live: point the window
            # at the newest event so a call's progress keeps arriving.
            latest = self.store.latest_seq(room_id)
            if latest > state["through_seq"]:
                state = {**state, "through_seq": latest}
        trace.notes["display"] = note
        self._note_slow_read("state", room_id, started, reused, trace)
        return state

    def _note_slow_read(self, read, room_id, started, reused, trace, *, loop_ms=None):
        """A display read that took _SLOW_READ_SECONDS or more appends one line
        to slow-reads.jsonl beside the room database: when, which room, whether
        a cached answer was reused, the total and each phase in milliseconds,
        a few sizes, and the trace's notes (for the list, what each row did).
        total_ms is how long the reader waited; loop_ms, how much of it the
        read held the thread that answers every request (the rest it waited
        for computations on other threads, which say their own "thread_ms"). A
        refresh on a thread (see _display_compute) writes its own line, read
        "listed_refresh" or "state_refresh"; it held up no request (loop_ms 0).
        Nothing it fails to write can fail the read."""
        total = time.perf_counter() - started
        if total < _SLOW_READ_SECONDS:
            return
        held = max(0.0, total - trace.waited) if loop_ms is None else loop_ms
        try:
            line = json.dumps({**trace.notes, "at": round(time.time(), 3), "read": read, "room_id": room_id,
                               "reused": reused, "total_ms": round(total * 1000, 1), "loop_ms": round(held * 1000, 1),
                               "phases_ms": _phases_ms(trace), "counts": trace.counts},
                              sort_keys=True, ensure_ascii=True)
            _append_bounded(self.store.path.parent / _SLOW_READ_LOG, (line + "\n").encode(), _SLOW_READ_LOG_BYTES)
        except Exception:
            pass  # A diagnostic line is never worth a failed read.

    async def read_room_events(self, room_id, **cursor):
        if self._closed:
            raise RoomError("service_stopping")
        return self.store.read_events(room_id, **cursor)

    async def read_room_text(self, room_id, reference):
        if self._closed:
            raise RoomError("service_stopping")
        return self.store.read_text(room_id, reference)

    async def read_room_job(self, room_id, job_id):
        snapshot = self._snapshot(room_id, poll=True, metadata_only=True)
        if not any(job["id"] == job_id for job in snapshot["jobs"]):
            raise RoomError("text_reference_not_found")
        projected = room_projection.room_state(snapshot, self.store.job_roles(room_id), self._native_permission, job_ids={job_id})
        return {"projection": "job_state_v1", "room_id": room_id, "through_seq": projected["through_seq"],
                "job": projected["jobs"][0]}

    def _room_lifecycle_reason(self, room_id):
        if (room_id in self._captures
                or any(room == room_id and not task.done() for (room, _), task in self._workers.items())
                or room_id in self._executions and not self._executions[room_id].done()):
            return "room_lifecycle_busy"
        return self.store.lifecycle_reason(room_id)

    def _require_active_room(self, room_id):
        room = self.store.snapshot(room_id, events=False)["room"]
        self.store._require_active(room)
        return room["id"]

    async def set_room_lifecycle(self, room_id, action, request_id=None):
        self._available()
        state = checked_lifecycle_action(action)
        if request_id is not None:
            operation = self.store.request_room_lifecycle(room_id, action, request_id)
            self._resume_lifecycle_operations()
            return self._lifecycle_response(operation)
        canonical = self.store.snapshot(room_id, events=False)["room"]["id"]
        if self.store.lifecycle_operations(room_id=canonical, pending_only=True):
            raise RoomError("room_lifecycle_busy")
        async with self._run_controls.setdefault(canonical, asyncio.Lock()):
            if state != "active":
                reason = self._room_lifecycle_reason(canonical)
                if reason:
                    raise RoomError(reason)
            self.store.set_lifecycle(canonical, action)
            return self._snapshot(canonical)

    @staticmethod
    def _lifecycle_response(operation):
        return {"room_id": operation["room_id"], "deleted": operation["action"] == "remove" and operation["status"] == "completed",
                "lifecycle_operation": operation}

    async def read_lifecycle_operation(self, operation_id=None, *, request_id=None):
        self._available()
        return self._lifecycle_response(self.store.lifecycle_operation(operation_id=operation_id, request_id=request_id))

    def _lifecycle_owned_work(self, room_id):
        return (room_id in self._captures or any(room == room_id and not task.done() for (room, _), task in self._workers.items())
                or room_id in self._executions and not self._executions[room_id].done())

    def _resume_lifecycle_operations(self):
        for operation in self.store.lifecycle_operations(pending_only=True):
            identifier = operation["id"]
            if time.monotonic() < self._lifecycle_retry_after.get(identifier, 0):
                continue
            task = self._lifecycle_tasks.get(identifier)
            if task is not None and not task.done():
                continue
            if identifier in self._lifecycle_waiting and self._lifecycle_owned_work(operation["room_id"]):
                continue
            self._lifecycle_waiting.discard(identifier)
            self._lifecycle_tasks[identifier] = asyncio.create_task(self._perform_lifecycle_operation(operation))

    @staticmethod
    def _lifecycle_cleanup_reason(snapshot, booted_at=None):
        # Identity/session uncertainty affects future model calls, not whether a
        # stopped chat can be hidden or deleted. Actual cleanup failures remain,
        # except for work that last started before this computer did: none of
        # its processes survived the restart, whatever its records left unconfirmed.
        if any(item["status"] in {"queued", "working"} for item in snapshot["jobs"] + snapshot["executions"]):
            return "room_lifecycle_busy"
        claimed, started = {}, {}
        for event in snapshot["events"]:
            if event["kind"] == "job_claimed":
                claimed[event["job_id"]] = max(claimed.get(event["job_id"], 0), event["created_at"])
            elif event["kind"] == "execution_started":
                started[event["run_id"]] = max(started.get(event["run_id"], 0), event["created_at"])
        def before_boot(moment):
            return booted_at is not None and moment is not None and moment < booted_at
        cleanup = {}
        for event in snapshot["events"]:
            if event["kind"] == "job_cleanup":
                cleanup[event["job_id"]] = event.get("cleanup_confirmed") is True or before_boot(claimed.get(event["job_id"]))
        if any(not confirmed for confirmed in cleanup.values()):
            return "team_cleanup_unconfirmed"
        if any(item.get("cleanup_confirmed") is not True
               and not (item.get("cleanup_confirmed") is None and cleanup.get(item["job_id"]) is True)
               and not before_boot(claimed.get(item["job_id"]))
               for item in snapshot["native_executions"]):
            return "team_cleanup_unconfirmed"
        for execution in snapshot["executions"]:
            if before_boot(started.get(execution["id"])):
                continue
            if (execution.get("result") is not None and execution["result"].get("cleanup_confirmed") is not True
                    or execution["id"] in started and execution.get("result") is None):
                return "team_cleanup_unconfirmed"
        return None

    def _booted_at(self):
        try:
            return self.booted_at()
        except Exception:
            return None

    async def _perform_lifecycle_operation(self, operation):
        from .room_purge import purge_room_files, RoomPurgeError
        room_id, identifier = operation["room_id"], operation["id"]
        try:
            async with self._run_controls.setdefault(room_id, asyncio.Lock()):
                if operation["action"] == "restore":
                    self.store.finish_lifecycle_operation(identifier)
                    return
                if operation["room_data_deleted"]:
                    # Left by an older version that kept retrying sessions after the
                    # room's files were gone: one more pass, then what remains is listed.
                    await self._cleanup_lifecycle_native_sessions(identifier)
                    self.store.finish_lifecycle_operation(identifier)
                    return
                snapshot = self.store.snapshot(room_id)
                if self._lifecycle_owned_work(room_id) or any(item["status"] in {"queued", "working"}
                                                            for item in snapshot["jobs"] + snapshot["executions"]):
                    await self._stop(room_id, code="lifecycle_requested")
                if self._lifecycle_owned_work(room_id):
                    self._lifecycle_waiting.add(identifier)
                    return  # The journal resumes when owned work actually ends.
                reason = self._lifecycle_cleanup_reason(self.store.snapshot(room_id), self._booted_at())
                if reason:
                    raise RoomError(reason)
                if operation["action"] == "archive":
                    if snapshot["room"]["mode"] == "native_project":
                        # Stopped, so nothing is building a tree here: what nothing refers to goes.
                        # Its partners' own trees stay for a restore; their unchanged files share storage.
                        with contextlib.suppress(Exception):  # Tidying never keeps a room from being archived.
                            await self._lifecycle_thread(self._set_aside_unreferenced, {room_id: "archived"})
                    self.store.finish_lifecycle_operation(identifier)
                    if snapshot["room"]["mode"] == "native_project":
                        threading.Thread(target=self._tree_upkeep, args=([room_id],), name="private-tree-upkeep",
                                         daemon=True).start()
                    return
                # Source and dependent rooms can both be deleted. Serialize the
                # short file phase so an export cannot resurrect a purged child.
                async with self._lifecycle_file_lock:
                    execution_ids = self.store.preflight_room_purge(room_id)
                    self.store.retain_lifecycle_session_targets(identifier, self._native_session_cleanup_targets(room_id))
                    unidentified = self._unidentified_native_calls(room_id)
                    await self._lifecycle_thread(self._retain_handoff_dependencies, room_id)
                    self.store.preflight_room_purge(room_id)
                    self.store.mark_lifecycle_destructive_started(identifier)
                    # Sessions are deleted where each is proven to be this room's. One that
                    # cannot be proven stays where it is and is listed in this journal, with
                    # its frozen target; it never keeps the room itself from being deleted.
                    await self._cleanup_lifecycle_native_sessions(identifier, unidentified=unidentified)
                    await self._lifecycle_thread(purge_room_files, self.workspace.parent, self.workspace, room_id,
                                                execution_ids=execution_ids)
                    self.store.purge_room_records(identifier)
                    self._projects.pop(room_id, None)
        except RoomPurgeError as error:
            self._fail_lifecycle_operation(identifier, error.code)
        except (RoomError, ProjectWorkspaceError, ProjectCatalogError) as error:
            self._fail_lifecycle_operation(identifier, error.code)
        except Exception:
            self._fail_lifecycle_operation(identifier, "purge_files_incomplete")

    def _fail_lifecycle_operation(self, identifier, code):
        self.store.finish_lifecycle_operation(identifier, error=code)
        # Normal operation polling resumes a partial deletion, without spinning
        # on each request while an IO fault persists. Restart discards the delay.
        if self.store.lifecycle_operation(operation_id=identifier)["status"] == "pending":
            self._lifecycle_retry_after[identifier] = time.monotonic() + 1

    async def _cleanup_lifecycle_native_sessions(self, identifier, *, unidentified=None):
        """One pass over the frozen targets; what it cannot prove deleted is recorded as pending."""
        from .native_session_purge import purge_native_sessions
        targets = self.store.lifecycle_session_targets(identifier)
        if not targets and not unidentified:
            return True
        commands = {}
        for adapter, locate in (("codex", adapters.find_codex), ("claude", adapters.find_claude)):
            if any(target["adapter"] == adapter for target in targets):
                try:
                    commands[adapter] = locate()
                except RuntimeError:
                    commands[adapter] = None
        operation = self.store.lifecycle_operation(operation_id=identifier)
        # Each session is purged in the home it was created in: the default
        # homes for the shared local login (the sanitized child environment
        # never inherits the user's own overrides), or the profile's own home.
        result = {"provider_managed_deleted": [], "already_missing": [], "pending": []}
        native = [target for target in targets if target["adapter"] not in {"kimi", "dsh"}]
        for home in dict.fromkeys(target.get("account_home") for target in native):
            group = [target for target in native if target.get("account_home") == home]
            if home is not None and (not isinstance(home, str) or not Path(home).is_absolute()):
                result["pending"] += [{"adapter": target["adapter"], "session_id": target["session_id"],
                                       "reason": "session_home_unconfirmed"} for target in group]
                continue
            homes = ({"codex_home": Path.home() / ".codex", "claude_home": Path.home() / ".claude"} if home is None
                     else {"codex_home": Path(home), "claude_home": Path(home)})
            try:
                part = await self._lifecycle_thread(purge_native_sessions, self.workspace.parent, self.workspace,
                    operation["room_id"], group, **homes, codex_cli=commands.get("codex"), claude_cli=commands.get("claude"))
            except Exception:
                part = {"provider_managed_deleted": [], "already_missing": [],
                        "pending": [{"adapter": target["adapter"], "session_id": target["session_id"],
                                     "reason": "native_session_cleanup_unconfirmed"} for target in group]}
            for key in result:
                result[key] += part[key]
        from .kimi_acp import delete_owned_session
        for target in targets:
            if target["adapter"] not in {"kimi", "dsh"}:
                continue
            try:
                if target["adapter"] == "kimi":
                    outcome = await delete_owned_session(target)
                else:
                    from .dsh_acp import delete_owned_session as delete_dsh_session
                    outcome = await self._lifecycle_thread(delete_dsh_session, target)
            except Exception:
                outcome = "pending"
            if outcome not in result:
                outcome = "pending"
            result[outcome].append({"adapter": target["adapter"], "session_id": target["session_id"],
                                    **({"reason": "native_session_cleanup_unconfirmed"} if outcome == "pending" else {})})
        result["cleanup_confirmed"] = not result["pending"]
        if unidentified is not None:
            result["unidentified_calls"] = unidentified
        return self.store.record_lifecycle_session_cleanup(identifier, result)

    @staticmethod
    async def _lifecycle_thread(function, *args, **kwargs):
        operation = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            while not operation.done():
                try:
                    await asyncio.shield(operation)
                except asyncio.CancelledError:
                    continue
            try:
                operation.result()
            except Exception:
                pass
            raise

    def _unidentified_native_calls(self, room_id):
        """Calls whose own session this room never learned: deletion cannot find what they may have left."""
        snapshot = self.store.snapshot(room_id)
        if snapshot["room"]["mode"] != "native_project":
            return 0
        observed = {item["job_id"] for item in snapshot["native_executions"]}
        claimed = {event["job_id"] for event in snapshot["events"] if event["kind"] == "job_claimed"}
        unknown = {job["id"] for job in snapshot["jobs"] if job["id"] in claimed and job["id"] not in observed}
        unknown.update(event["job_id"] for event in snapshot["events"]
                       if event["kind"] == "native_session_cleanup_identity" and event["confirmed"] is not True)
        return len(unknown)

    def _native_session_cleanup_targets(self, room_id):
        candidates = set()
        for member in self.store.member_ids(room_id):
            candidates.add(str(self.workspace / room_id / member))
            state = self.store.native_workspace(room_id, member)
            if state is not None:
                candidates.add(state["project"])
        for event in self.store.snapshot(room_id)["events"]:
            if event["kind"] == "native_partial_workspace_transferred":
                candidates.update(event[key] for key in ("source_project", "previous_receiver_project") if event.get(key))
            elif event["kind"] == "native_private_trees_released":
                candidates.update(path for path in event.get("projects", []) if isinstance(path, str))
        native = self.workspace.parent / "native-workspaces" / room_id
        transfers = self.workspace.parent / "native-transfers" / room_id
        for root, suffix in ((native, "project"), (transfers, "receiver/project")):
            if root.is_dir() and not root.is_symlink():
                for child in root.iterdir():
                    project = child / suffix
                    if not child.is_symlink() and project.is_dir() and not project.is_symlink():
                        candidates.add(str(project))
        return [{**record, "owned_cwds": sorted(candidates), "created_before": self.clock()}
                for record in self.store.native_session_cleanup_records(room_id)]

    def _connection_lost(self, job, result):
        """Did this call end because the model service could not be reached, with its session intact?

        Either this machine has no network right now, or the call's own last
        words carry one of the system's network errors. Answered without
        yielding: between a call's return and its handling nothing else may
        run, or a cancellation would land on a finished call as if it were live.
        """
        if not resumable_after_outage(job["session_id"], result):
            return False
        if not self.route_available():
            return True
        return network_state.names_network_error(self.store.last_job_words(job["id"]))

    async def _wait_for_connection(self, job, attempt):
        """Pause, then wait until this machine has a network again. Nothing runs and nothing is spent meanwhile."""
        delay = _CONNECTION_BACKOFF_SECONDS[min(attempt, len(_CONNECTION_BACKOFF_SECONDS)) - 1]
        while True:
            await asyncio.sleep(delay)
            remaining = seconds_available(job["deadline"], self.clock())
            if remaining is not None and remaining <= 0:
                raise RoomError("deadline_exceeded")
            if self.route_available():
                return
            delay = _CONNECTION_POLL_SECONDS

    def _retain_native_session_identity(self, job, observation, session_id=None):
        """Use returned identity or this invocation's exact receipt, never latest."""
        if (observation.get("never_started") is True and observation.get("cleanup_confirmed") is True
                and observation.get("side_effects_possible") is False
                and type(observation.get("tool_calls")) is int and observation["tool_calls"] == 0
                and type(observation.get("tool_results")) is int and observation["tool_results"] == 0
                and observation.get("receipt_path") is None and session_id is None):
            return
        source = "native_result"
        try:
            if session_id is None:
                source = "owned_receipt"
                path = Path(observation["receipt_path"])
                directory = self.workspace.parent / "native-receipts" / job["room_id"]
                if path.parent != directory or path.suffix != ".jsonl":
                    raise ValueError("unowned receipt")
                checked_id(path.stem)
                from .room_purge import _open_absolute
                parent = _open_absolute(directory)
                try:
                    descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                    with os.fdopen(descriptor, "rb") as stream:
                        info = os.fstat(stream.fileno())
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                            raise ValueError("unsafe receipt")
                        line = stream.readline(4097)
                        after = os.fstat(stream.fileno())
                        if (len(line) > 4096 or not line.endswith(b"\n")
                                or (info.st_ino, info.st_size, info.st_mtime_ns) !=
                                   (after.st_ino, after.st_size, after.st_mtime_ns)):
                            raise ValueError("incomplete or changed receipt header")
                        row = adapters._strict_json(line)
                finally:
                    os.close(parent)
                data = row.get("data") if isinstance(row, dict) and row.get("channel") == "stdout" else None
                if (job["adapter"] == "codex" and isinstance(data, dict)
                        and set(data) == {"type", "thread_id"} and data["type"] == "thread.started"):
                    session_id = data["thread_id"]
                elif (job["adapter"] == "claude" and isinstance(data, dict)
                        and set(data) == {"type", "subtype", "session_id"}
                        and data["type"] == "system" and data["subtype"] == "init"):
                    session_id = data["session_id"]
                elif job["adapter"] == "kimi" and isinstance(row, dict) and row.get("type") == "kimi_native_turn":
                    session_id = row.get("session_id")
                else:
                    raise ValueError("missing primary identity")
            valid_identity = (bounded_session_id(session_id) if job["adapter"] == "kimi" else checked_id(session_id))
            if not isinstance(session_id, str) or valid_identity != session_id:
                raise ValueError("invalid primary identity")
            if job["session_id"] is not None and session_id != job["session_id"]:
                raise ValueError("resume identity mismatch")
        except (OSError, ValueError, KeyError, TypeError, RecursionError, RoomError):
            session_id = None
        self.store.retain_native_session_identity(job["id"], session_id, source=source)

    def _retain_handoff_dependencies(self, source_room_id):
        """Move exact B/D inputs into each child's ownership, never chat logs."""
        for handoff in self.store.handoff_dependents(source_room_id):
            child = handoff["room_id"]
            retained = self.store.handoff_exports(child)
            binding = {key: handoff[key] for key in ("source_room_id", "source_run_id", "revision", "digest")}
            if retained is not None:
                if retained["binding"] != binding:
                    raise RoomError("purge_dependency_unconfirmed")
                self._verify_handoff_exports(child, retained)
                continue
            root = self.workspace.parent / "native-handoffs" / child / ("retained-" + str(uuid4()))
            if any(path.is_symlink() for path in (root, *root.parents)):
                raise RoomError("purge_dependency_unconfirmed")
            root.mkdir(mode=0o700, parents=True)
            source = self._project(source_room_id)
            metadata = {"binding": binding}
            for label, revision in (("baseline", 1), ("previous", handoff["revision"])):
                directory = root / label
                manifest = source.materialize_snapshot(directory, revision)
                metadata[label] = {"directory": str(directory), "manifest": manifest}
            self._verify_handoff_exports(child, metadata)
            self.store.save_handoff_exports(child, metadata)

    def _verify_handoff_exports(self, child, metadata):
        root = self.workspace.parent / "native-handoffs" / child
        for label in ("baseline", "previous"):
            directory = Path(metadata[label]["directory"])
            if not directory.is_relative_to(root) or any(path.is_symlink() for path in (directory, *directory.parents)):
                raise RoomError("purge_dependency_unconfirmed")
            for entry in metadata[label]["manifest"]["files"]:
                name = Path(entry["path"])
                path = directory / name
                if name.is_absolute() or ".." in name.parts or any(part.is_symlink() for part in (path, *path.parents)):
                    raise RoomError("purge_dependency_unconfirmed")
                descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(descriptor, "rb") as stream:
                    observed = os.fstat(stream.fileno())
                    if not stat.S_ISREG(observed.st_mode) or observed.st_size != entry["bytes"]:
                        raise RoomError("purge_dependency_unconfirmed")
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                if digest != entry["sha256"]:
                    raise RoomError("purge_dependency_unconfirmed")

    @staticmethod
    def _message_request_identity(room_id, text, target, *, source="user", intent=None, binding=None,
                                  work_mode=None, runtime_settings=None):
        if intent is None:
            identity = ["message", checked_id(room_id), text, target] + ([source] if source != "user" else [])
        else:
            if source != "user":
                raise RoomError("user_continuation_required")
            if intent != "continue" or not isinstance(binding, dict) or set(binding) != {"run_id", "revision", "digest"}:
                raise RoomError("invalid_request")
            identity = ["continue-message", room_id, text, target, binding]
        if work_mode is not None or runtime_settings is not None:
            if source != "user":
                raise RoomError("user_runtime_settings_required")
            if work_mode is not None:
                if work_mode not in {"plan", "build"}:
                    raise RoomError("invalid_work_mode")
                identity.append({"work_mode": work_mode})
            if runtime_settings is not None:
                if not isinstance(runtime_settings, dict):
                    raise RoomError("invalid_runtime_settings")
                identity.append({"runtime_settings": runtime_settings})
        return identity

    async def read_message_receipt(self, room_id, text, target, request_id, *, intent=None, binding=None,
                                   work_mode=None, runtime_settings=None):
        # A receipt query never validates a new catalog or applies preferences.
        if self._closed:
            raise RoomError("service_stopping")
        text = _visible(checked_message(text))
        identity = self._message_request_identity(room_id, text, target, intent=intent, binding=binding,
                                                  work_mode=work_mode, runtime_settings=runtime_settings)
        return self.store.message_receipt(room_id, request_id, identity)

    def _member_invitation(self, snapshot):
        """Passive catalog projection: looking at a room never starts a CLI."""
        room = snapshot["room"]
        supported = snapshot.get("team") is not None or room["mode"] == "text"
        current = {member["id"] for member in snapshot["members"]}
        profiles = ({profile["id"]: profile for profile in self.partner_manager.profiles()}
                    if self.partner_manager is not None else {})
        candidates = []
        for spec in self.registry.describe():
            identifier = spec["id"]
            if identifier in current or identifier not in self.store.agents:
                continue
            if profiles and not profiles.get(identifier, {}).get("selectable"):
                continue
            if room["mode"] == "native_project" and not native_spec_supported(self.registry.get(identifier)):
                continue
            candidates.append({key: spec[key] for key in ("id", "name", "adapter", "avatar", "bean_style")})
        reason = ("invitation_mode_unsupported" if not supported else
                  "room_removed" if room["lifecycle_state"] == "removed" else
                  "room_archived" if room["lifecycle_state"] != "active" else
                  "agent_unavailable" if not candidates else None)
        return {"supported": supported, "can_invite": reason is None, "reason": reason, "candidates": candidates}

    async def invite_members(self, room_id, participants, request_id, *, source="user"):
        self._available()
        if source != "user":
            raise RoomError("user_member_invitation_required")
        room_id = checked_id(room_id)
        self.store.invitation_parameters(room_id, participants)
        if self.store.invitation_request_seen(room_id, participants, request_id):
            return self._snapshot(room_id)
        self._sync_partners()
        snapshot = self.store.snapshot(room_id)
        current = {member["id"] for member in snapshot["members"]}
        added = [provider for provider in participants if provider not in current]
        eligible = {candidate["id"] for candidate in self._member_invitation(snapshot)["candidates"]}
        if any(provider not in eligible for provider in added):
            raise RoomError("agent_unavailable")
        await self._guard_availability(added)
        added = self.store.invite_members(room_id, participants, request_id)
        # Only start the new peers' already-queued work. A membership change
        # must not reconcile, cancel, or restart an old peer's in-flight call.
        for provider in added:
            if self.store.queued_for(room_id, provider):
                key = (room_id, provider)
                if key not in self._workers or self._workers[key].done():
                    worker = asyncio.create_task(self._work(room_id, provider))
                    self._workers[key] = worker
                    worker.add_done_callback(self._worker_done)
        return self._snapshot(room_id)

    def _user_spoke(self, room_id, target, source):
        """The user's own word to the room. A partner whose own account refused
        its call may try once more: the user may have fixed that account. The
        host never does this by itself (BY_HOST)."""
        if _BY_HOST.get():
            return
        partners = None if target in {"all", "both"} else {partner_of(target)}
        try:
            self.store.release_account_refusals(room_id, partners, source=source)
        except RoomError:
            pass  # The action itself says what is wrong with the room.

    def _partner_account_changed(self, partners):
        """The user changed these partners' login or settings, or enabled them
        again: in every active room, a call their account refused may go again."""
        for room in self.store.list_rooms()["rooms"]:
            try:
                released = self.store.release_account_refusals(room["id"], set(partners), source="partner_settings")
            except RoomError:
                continue
            if released:
                self._wake(room["id"])

    def user_continues(self, room_id, target="all"):
        """The user told the room to go on. This host only holds the partners
        in one room; whether a partner can work is the partner's to answer.

        What the host remembers about anyone's quota is dropped, so a limit
        that has since lifted (or that the provider no longer reports at all)
        cannot keep the user's message from arriving. A partner the user named
        is handed the work even if its usage still reads as spent: its own
        reply then says so in the room, as it would in its own terminal."""
        if self.partner_manager is None:
            return
        try:
            members = {partner_of(member["id"]) for member in self.store.snapshot(room_id, events=False)["members"]}
        except RoomError:
            return
        named = partner_of(target) if isinstance(target, str) and target not in {"all", "both"} else None
        chosen = sorted(member for member in members if named in {None, member})
        for partner in chosen:
            try:
                self.partner_manager.lift_quota_hold(partner)
            except PartnerError:
                continue
            if named:
                self._user_named[partner] = time.monotonic() + _USER_NAMED_SECONDS
        self._user_lifted[room_id] = set(chosen)

    async def send_message(self, room_id, text, target, request_id, *, source="user", intent=None, binding=None,
                           work_mode=None, runtime_settings=None):
        self._available()
        text = _visible(checked_message(text))
        if source == "user" and intent is not None:
            self.user_continues(room_id, target)
        update = {key: value for key, value in {"work_mode": work_mode, "runtime_settings": runtime_settings}.items() if value is not None}
        identity = (self._message_request_identity(room_id, text, target, source=source, intent=intent, binding=binding, **update)
                    if intent is not None or update else None)
        if identity is not None and self.store.natural_message_seen(room_id, request_id, identity):
            return self._snapshot(room_id)
        if source == "user":
            self._user_spoke(room_id, target, "user_message")
        try:
            with self._one_action(room_id):
                return self._after_message(room_id,
                    await self._send_message(room_id, text, target, request_id, source, intent, binding, update, identity))
        except RoomError:
            # The user wrote against the state they saw. When the host's own
            # automatic continue moved the room on in the meantime, the message
            # is still theirs to deliver: decide again, once, against the
            # current run. The request keeps its original identity.
            if intent is None or not self.store.host_continued_from(room_id, binding):
                raise
            current = self._natural_continuation(self._snapshot(room_id), target=target)
            if current is None:
                raise
            return self._after_message(room_id,
                await self._send_message(room_id, text, target, request_id, source, intent, current["binding"], update, identity))

    def _after_message(self, room_id, snapshot):
        """A message that got a run going also carries what was said while the room could not continue."""
        if self.store.deliver_held_messages(room_id):
            return self._snapshot(room_id)
        return snapshot

    def _hold_message(self, snapshot, text, target, request_id, source, reason, identity):
        """The user's words are never refused because the room cannot continue
        right now: they are kept, shown, and handed to the next run. An
        archived room is the one place a message has nowhere to go."""
        if source != "user" or reason == "room_archived" or snapshot["room"]["lifecycle_state"] != "active":
            raise RoomError(reason)
        checked_target(target, tuple(member["id"] for member in snapshot["members"]))
        self.store.hold_user_message(snapshot["room"]["id"], text, target, request_id, reason, request_identity=identity)
        return self._snapshot(snapshot["room"]["id"])

    async def _send_message(self, room_id, text, target, request_id, source, intent, binding, update, identity):
        if intent is not None:
            snapshot = self._snapshot(room_id)
            continuation = self._natural_continuation(snapshot, target=target)
            if continuation is None or continuation["binding"] != binding:
                raise RoomError("team_run_conflict")
            if not continuation["can_send"]:
                return self._hold_message(snapshot, text, target, request_id, source, continuation["reason"], identity)
            checked_target(target, tuple(member["id"] for member in snapshot["members"]))
            action = continuation["action"]
            if action == "handoff-message":
                # The handoff stands still because nobody reads as having quota.
                # The user's continue does not wait behind that reading: it
                # starts the room the way it would with no handoff pending.
                direct = (self._natural_continuation(snapshot, target=target, past_quota_wait=True)
                          if source == "user" and (snapshot["current_run"].get("native_quota_handoff") or {}).get("state") == "blocked"
                          else None)
                if direct and direct["can_send"] and direct["action"] not in {"message", "handoff-message"}:
                    try:
                        return await self._send_natural_action(snapshot, direct["action"], text, request_id, binding, identity,
                                                               update, target=target)
                    except RoomError as error:
                        if error.code not in _QUOTA_REFUSALS:
                            raise
                self.store.queue_quota_handoff_message(room_id, text, target, request_id, binding,
                    source=source, request_identity=identity)
                return self._snapshot(room_id)
            if action != "message":
                return await self._send_natural_action(snapshot, action, text, request_id, binding, identity, update, target=target)
        canonical = self.store.snapshot(room_id, events=False)["room"]["id"]
        async with self._run_controls.setdefault(canonical, asyncio.Lock()):
            self._require_active_room(canonical)
            if identity is not None and self.store.natural_message_seen(canonical, request_id, identity):
                return self._snapshot(canonical)
            snapshot = self._snapshot(canonical)
            if intent is not None:
                self._expected_run(snapshot, **binding)
                recipients = checked_target(target, tuple(member["id"] for member in snapshot["members"]))
                retired = (snapshot.get("objective") or {}).get("retired_partners") or {}
                availability_members = (recipients if self._natural_continuation(snapshot, target=target)["action"] in {"message", "directed-objective"}
                                        else [member["id"] for member in snapshot["members"] if member["id"] not in retired])
                policy, reached = (snapshot.get("objective") or {}).get("execution_policy"), []
                try:
                    quota_blocked = await self._guard_continue_availability(availability_members, policy, source == "user")
                except RoomError as error:
                    reached = self._user_word_reaches(error, availability_members) if source == "user" else []
                    if not reached:
                        raise
                    quota_blocked = await self._guard_continue_availability(reached, policy, True)
                snapshot = self._snapshot(canonical)
                self._expected_run(snapshot, **binding)
                continuation = self._natural_continuation(snapshot, target=target)
                if not continuation["can_send"]:
                    return self._hold_message(snapshot, text, target, request_id, source, continuation["reason"], identity)
                action = continuation["action"]
                quota_recovered = self._quota_recovered(snapshot, reached)
            else:
                quota_blocked, quota_recovered = [], []
            if intent is None or action == "message":
                change = self._checked_runtime_change(snapshot, **update)
                fresh = self.store.send_message(canonical, text, target, request_id,
                    source=source, available_agents=self.registry.ids(), request_identity=identity,
                    quota_recovered=quota_recovered, runtime_change=change)
                for provider in quota_blocked:
                    self._retire_quota(canonical, provider, "agent_quota_exhausted")
                if fresh:
                    # A partner in the middle of a call hears it now, not when the call ends.
                    partners = (set(self.store.partner_ids(canonical)) if target in {"all", "both"} else {target})
                    self._hand_to_running_calls(canonical, partners, "Message from the user, sent while this call was running",
                                                text, kind="user_message", author="user")
                if fresh and (self.store.snapshot(canonical, events=False).get("objective") or {}).get("status") != "complete":
                    self._wake(canonical)
                return self._snapshot(canonical)
        return await self._send_natural_action(snapshot, action, text, request_id, binding, identity, update, target=target)

    async def _send_natural_action(self, snapshot, action, text, request_id, binding, identity, runtime_update=None, *, target="all"):
        room_id = snapshot["room"]["id"]
        if target not in {"all", "both"} and action in {"restart-objective", "followup-objective"}:
            action = "directed-objective"
        recover = dict(user_message=text, _request_identity=identity, _runtime_update=runtime_update, _message_target=target)
        if action == "recover-native":
            return await self.recover_native(room_id, request_id, **binding, **recover)
        extra = {"user_message": text, "_request_identity": identity, "_runtime_update": runtime_update, "_message_target": target}
        if action == "answer":
            extra = {"text": text, "_request_identity": identity, "_runtime_update": runtime_update, "_message_target": target}
        if action in {"answer", "resume"}:
            extra["objective_id"] = snapshot["objective"]["id"]
        if action in {"objective", "restart-objective", "directed-objective"}:
            extra["execution_policy"] = {"mode": "autonomous"}
        try:
            return await self.objective_action(room_id, action, request_id, **binding, **extra)
        except RoomError as error:
            # A natural continue whose own audit refused (private edits it cannot
            # place, a session it cannot vouch for, or delivered bytes that moved)
            # uses the generic audited recovery. A direct restart request still
            # keeps its binding conflict; neither path replays an old call.
            if (action not in {"restart-objective", "directed-objective"}
                    or not (error.code.startswith("native_recovery_") or error.code in _GENERIC_RESTART_AFTER
                            or error.code == "objective_binding_changed")):
                raise
            return await self._recover_native(room_id, request_id, **binding, **recover, _generic=True)

    @staticmethod
    def _expected_run(snapshot, run_id, revision, digest):
        current = snapshot.get("current_run")
        if (current is None or current["id"] != run_id or current["revision"] != revision
                or current["digest"] != digest):
            raise RoomError("team_run_conflict")
        return current

    async def start_run(self, room_id, text, target, request_id, *, run_id, revision, digest, retry=False, source="user", work_mode=None, runtime_settings=None, execution_policy=None):
        self._available()
        self._require_active_room(room_id)
        # Validate before any await or cleanup; repeated request IDs return the
        # recorded room even after its current run has changed.
        text = _visible(checked_message(text))
        if source == "mcp" and not retry and work_mode is None and runtime_settings is None and execution_policy is None:
            followup = await self._followup_from_outside(room_id, text, target, request_id,
                                                         {"run_id": run_id, "revision": revision, "digest": digest})
            if followup is not None:
                return followup
        if self.store.run_request_seen(room_id,text,target,request_id,run_id=run_id,revision=revision,digest=digest,retry=retry,source=source,work_mode=work_mode,runtime_settings=runtime_settings,execution_policy=execution_policy):
            return self._snapshot(room_id)
        canonical = self.store.snapshot(room_id, events=False)["room"]["id"]
        async with self._run_controls.setdefault(canonical,asyncio.Lock()):
            self._require_active_room(canonical)
            if self.store.run_request_seen(canonical,text,target,request_id,run_id=run_id,revision=revision,digest=digest,retry=retry,source=source,work_mode=work_mode,runtime_settings=runtime_settings,execution_policy=execution_policy):
                return self._snapshot(canonical)
            snapshot = self._snapshot(canonical)
            current = self._expected_run(snapshot,run_id,revision,digest)
            if snapshot["room"]["mode"] == "native_project" and self.store.native_continuation_requires_recovery(canonical):
                raise RoomError("native_recovery_required")
            if (snapshot.get("objective") or {}).get("can_answer"):
                raise RoomError("objective_answer_required")
            settings = self._checked_runtime_settings(
                runtime_settings if runtime_settings is not None else current["runtime_settings"],
                [member["id"] for member in snapshot["members"]], work_mode or current["work_mode"],
                eligible_members=self.store.dispatchable_member_ids(canonical))
            quota_blocked = await self._guard_objective_availability(self.store.dispatchable_member_ids(canonical), execution_policy)
            if (snapshot["room"]["mode"] == "python_sandbox"
                    and not read_only(work_mode or current["work_mode"], settings)
                    and not (await self._execution_ready())["available"]):
                raise RoomError("execution_unavailable")
            if retry:
                if snapshot["team"]["phase"] != "ready_for_user":
                    outbox_preparation = self.store.mark_outbox_preparation(request_id)
                    stopped = await self._stop(canonical,code="explicit_new_attempt",status="interrupted",
                        **({"outbox_request_id": request_id} if outbox_preparation else {}))
                    if stopped.get("cancellation_confirmed") is not True:
                        raise RoomError("team_cleanup_unconfirmed")
            elif not current["can_continue"] and not (execution_policy is not None and current.get("can_start_suggested_goal")):
                raise RoomError("team_retry_required" if snapshot["team"]["phase"] in {"stopped","unknown","interrupted","cancelled"} else "team_run_not_ready")
            if any(not task.done() for (room,_),task in self._workers.items() if room == canonical):
                raise RoomError("team_run_not_ready")
            members = self.store.snapshot(canonical, events=False)["members"]
            if any(self.registry.get(member["id"]) is None for member in members if member["id"] in self.store.dispatchable_member_ids(canonical)):
                raise RoomError("agent_unavailable")
            self.store.start_run(canonical,text,target,request_id,run_id=run_id,revision=revision,digest=digest,retry=retry,source=source,work_mode=work_mode,runtime_settings=runtime_settings,execution_policy=execution_policy)
            for member in quota_blocked:
                self._retire_quota(canonical, member, "agent_quota_exhausted")
            self._wake(canonical)
            return self._snapshot(canonical)

    async def _followup_from_outside(self, room_id, text, target, request_id, binding):
        """A follow-up to a finished goal, sent through the local MCP entry, goes on as one typed in the app would.

        The user started that goal and chose how the room works on its own. A
        follow-up changes neither: it keeps the room's permission and members,
        accepts nothing and starts no goal in a room that never had one. It
        is recorded as coming from the entry, not from the user. Without this
        the entry could only start a plain round, which a single partner out
        of quota refuses outright.
        """
        if self.store.objective_action_seen(room_id, "followup-objective", request_id, [binding]):
            return self._snapshot(room_id)
        continuation = self._natural_continuation(self._snapshot(room_id), target=target)
        if continuation is None or continuation["action"] != "followup-objective" or continuation["binding"] != binding:
            return None
        return await self.objective_action(room_id, "followup-objective", request_id, **binding, user_message=text,
                                           _message_target=target, _message_source="mcp")

    def _fork_unavailable(self, snapshot, *, active=False):
        if not snapshot.get("team") or snapshot["room"]["mode"] not in {"python_artifacts", "python_sandbox"}:
            return "fork_source_unavailable"
        if active or any(item["status"] in {"queued", "working"} for item in snapshot["jobs"] + snapshot["executions"]):
            return "team_run_not_ready"
        if (not snapshot.get("project", {}).get("available") or not snapshot["project"].get("files")
                or any(job.get("error") == "project_commit_unconfirmed" for job in snapshot["jobs"])):
            return "fork_source_unavailable"
        run_ids = {run["id"] for run in snapshot["runs"]}
        if (any(execution["team_run_id"] not in run_ids for execution in snapshot["executions"])
                or self._team_worker_cleanup_unknown(snapshot) or any(self._team_cleanup_unknown({**snapshot, "current_run": run})
                                                             for run in snapshot["runs"])):
            return "team_cleanup_unconfirmed"
        if any(self.registry.get(member["id"]) is None or partner_of(member["id"]) not in self.store.agents
               or self.registry.get(member["id"]).adapter != member["adapter"] for member in snapshot["members"]):
            return "agent_unavailable"
        return None

    async def fork_room(self, room_id, text, target, request_id, *, run_id, revision, digest, source="user"):
        """Copy committed Python files into a new explicitly authorized task."""
        self._available()
        if source != "user":
            raise RoomError("user_fork_required")
        room_id, run_id = checked_id(room_id), checked_id(run_id)
        text = _visible(checked_message(text))
        if (type(revision) is not int or revision < 1 or not isinstance(digest, str)
                or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                or not isinstance(target, str) or (target not in {"all", "both"} and not safe_agent_id(target))):
            raise RoomError("invalid_request")
        async with self._run_controls.setdefault(room_id, asyncio.Lock()):
            self._require_active_room(room_id)
            previous = self.store.snapshot(room_id)
            participants = [member["id"] for member in previous["members"]]
            origin = {"room_id": room_id, "run_id": run_id, "revision": revision, "sha256": digest}
            options = {"mode": previous["room"]["mode"], "participants": participants,
                       "artifact_origin": origin, "collaboration": True}
            source_run = next((run for run in previous["runs"] if run["id"] == run_id), None)
            if source_run and source_run["work_mode"] != "legacy":
                options["work_mode"] = source_run["work_mode"]
            seen = self.store.creation_request_seen(text, target, request_id, **options)
            if seen:
                return self._snapshot(seen)
            snapshot = self._snapshot(room_id)
            self._expected_run(snapshot, run_id, revision, digest)
            active = any(room == room_id and not worker.done() for (room, _), worker in self._workers.items())
            execution = self._executions.get(room_id)
            active = active or (execution is not None and not execution.done())
            reason = self._fork_unavailable(snapshot, active=active)
            if reason:
                raise RoomError(reason)
            artifact = self._project(room_id).snapshot(revision=revision)
            if _project_digest(artifact) != digest:
                raise RoomError("team_run_conflict")
            return await self._create_room(text, target, request_id, artifact_seed=artifact, **options)

    async def accept_run(self, room_id, request_id, *, run_id, revision, digest, source="user"):
        self._available()
        if source != "user":
            raise RoomError("user_acceptance_required")
        self._require_active_room(room_id)
        if self.store.accept_request_seen(room_id,request_id,run_id=run_id,revision=revision,digest=digest):
            return self._snapshot(room_id)
        async with self._run_controls.setdefault(room_id,asyncio.Lock()):
            self._require_active_room(room_id)
            snapshot = self._snapshot(room_id)
            current = self._expected_run(snapshot,run_id,revision,digest)
            if not current["can_accept"] and current["accepted_at"] is None:
                raise RoomError("team_run_not_ready")
            self.store.accept_run(room_id,request_id,run_id=run_id,revision=revision,digest=digest)
            return self._snapshot(room_id)

    async def interrupt_tool(self, room_id, job_id, *, source="user"):
        """End the command a partner is waiting on; the partner's call carries on.

        What Esc or Ctrl+C does in the CLI: the partner gets the command's
        failure back, goes on, and reads what the user sent meanwhile.
        """
        self._available()
        if source != "user":
            raise RoomError("user_tool_interrupt_required")
        self._require_active_room(room_id)
        pid = self.store.native_call_process(room_id, job_id)
        if pid is None:
            raise RoomError("tool_interrupt_unavailable")
        try:
            commands = await asyncio.to_thread(native_adapters.interrupt_tools, pid)
        except (OSError, subprocess.SubprocessError, RuntimeError):
            raise RoomError("tool_interrupt_unavailable") from None
        self.store.record_tool_interrupted(job_id, reason="user", commands=commands)
        return self._snapshot(room_id)

    async def withdraw_task(self, room_id, request_id, *, run_id, task_id, include_dependents=False, source="user"):
        """The user takes an unfinished task (and what needs it) out of the current round."""
        self._available()
        if source != "user":
            raise RoomError("user_task_withdraw_required")
        self._require_active_room(room_id)
        async with self._run_controls.setdefault(room_id, asyncio.Lock()):
            self._require_active_room(room_id)
            self.store.withdraw_task(room_id, request_id, run_id=run_id, task_id=task_id,
                                     include_dependents=include_dependents)
            self._finish_withdrawals(room_id)
            self._wake(room_id)
            return self._snapshot(room_id)

    async def answer_task(self, room_id, request_id, *, run_id, task_id, text, option=None, source="user"):
        """The user answers a task that waits on their decision or permission; the rest of the room is not held up.

        option: the label of the task's option the user chose; their words in text may then be empty."""
        self._available()
        if source != "user":
            raise RoomError("user_task_answer_required")
        text = (_visible(checked_message(text)) if option is None or isinstance(text, str) and text.strip()
                else "")
        self._require_active_room(room_id)
        async with self._run_controls.setdefault(room_id, asyncio.Lock()):
            self._require_active_room(room_id)
            self.store.answer_task(room_id, request_id, run_id=run_id, task_id=task_id, text=text, option=option)
            self._wake(room_id)
            return self._snapshot(room_id)

    def _finish_withdrawals(self, room_id):
        """Take withdrawn, never-accepted bytes out of the shared project and idle private trees.

        Safe to repeat: each step is recorded once and the project restore is
        idempotent by its proposal id. Returns False while a restore is still owed.
        """
        restores = self.store.pending_withdrawal_restores(room_id)
        discards = self.store.withdrawal_discard_providers(room_id)
        if not restores and not discards:
            return True
        snapshot = self.store.snapshot(room_id)
        mode = snapshot["room"]["mode"]
        settled = True
        for event in restores:
            if mode not in PROJECT_MODES:
                break
            try:
                result = self._project(room_id).restore_paths("withdraw:" + event["withdrawal_id"],
                    event["restore"]["paths"], event["restore"]["job_ids"])
            except (ProjectWorkspaceError, OSError):
                settled = False
                continue
            self.store.record_withdrawal_restored(room_id, event["withdrawal_id"], revision=result["revision"], paths=result["paths"])
        if mode == "native_project":
            busy = {job["provider"] for job in snapshot["jobs"] if job["status"] == "working"}
            for member in _sessions(snapshot):
                if member["id"] not in discards or member["id"] in busy:
                    continue  # a busy partner's next call discards them first, in _prepare_native_workspace
                state = self.store.native_workspace(room_id, member["id"])
                try:
                    self._discard_withdrawn_private(room_id, member["id"],
                                                    None if state is None or state.get("partial_archive") else state)
                except RoomError as error:
                    # The bytes stay private and unpublished; dispatch stops rather than collect them later.
                    self.store.block_dispatch(room_id, member["id"], error.code)
        return settled

    def _discard_withdrawn_private(self, room_id, provider, state=None):
        """Drop a withdrawn task's unsubmitted bytes before this partner's next call can collect them."""
        pending = self.store.pending_withdrawal_discards(room_id, provider)
        if not pending:
            return state
        paths = sorted({path for entry in pending for path in entry["paths"]})
        if state is not None:
            try:
                state, _ = native_workspace.discard_paths(state["project"], state, paths)
            except (native_workspace.NativeWorkspaceError, OSError):
                raise RoomError("native_recovery_unpublished_changes") from None
            self.store.save_native_workspace(room_id, provider, state)
        self.store.record_withdrawal_discarded(room_id, provider, [entry["withdrawal_id"] for entry in pending], paths)
        return state

    def _carry_departed_files(self, job, state, cancelled=None):
        """Bring what a departed identity left into this tidy call's own private copy, before the call begins.

        The task was handed out for those files (_tidy_departed_changes); its call
        finds them already changed in its own tree, at the same paths, and sorts them
        out as it would its own: what it keeps is published with its result, what it
        removes is gone. Only files still exactly as they were handed out, onto the
        published version they were changed from (native_workspace.carry_changes);
        the rest stays in the other copy. A later call of the task carries only what
        no earlier one brought into this same copy, so one cut off on the way is
        finished by the next, and a file an earlier call removed or changed stays
        as that call left it. Runs with this call claimed, so nothing else writes
        this tree meanwhile; the other one is only read."""
        if job["team"]["job_phase"] != "work" or job["team"]["task_id"] is None:
            return
        carry = self.store.private_tidy_carry(job["room_id"], job["team"]["task_id"])
        if carry is None:
            return
        source = self.store.native_workspace(job["room_id"], carry["source"])
        if source is None or source.get("partial_archive"):
            return
        kept = self._kept_for_tasks(job["room_id"], job["provider"], excluding=job["team"]["task_id"])
        earlier = self.store.private_tidy_carried(job["room_id"], job["team"]["task_id"], state["project"])
        carried = native_workspace.carry_changes(state["project"], state, source["project"], source,
                                                 [file for file in carry["files"]
                                                  if file["path"].casefold() not in kept and file["path"] not in earlier],
                                                 cancelled)
        if carried:
            self.store.record_private_tidy_carried(job["room_id"], job["provider"], job["team"]["task_id"],
                                                   carry["source"], carried, state["project"])

    def _release_carried_private(self, room_id, provider, state=None):
        """Put back, in this identity's copy, what the host carried out of it into another session's tidy task.

        Those files are that task's now: its partner keeps or removes them. Left here
        they would come back as this copy's own when its partner is called again,
        merged with what the other one published, or still there where it removed
        them, and be handed out a second time. Only a file still exactly as it was
        carried is put back; one changed since is this copy's own again. Runs as this
        identity's call begins, like the discard of withdrawn work, so no call of its
        own is in the tree meanwhile."""
        pending = self.store.pending_tidy_releases(room_id, provider)
        if not pending:
            return state
        paths = []
        if state is not None:
            paths = sorted({file["path"] for entry in pending for file in entry["files"]
                            if self._private_digest(state, file["path"]) == file["sha256"]})
            if paths:
                try:
                    state, _ = native_workspace.discard_paths(state["project"], state, paths)
                except (native_workspace.NativeWorkspaceError, OSError):
                    return state  # They stay out of its scans (TeamStore.private_tidy_held); its next call tries again.
                self.store.save_native_workspace(room_id, provider, state)
        self.store.record_private_tidy_released(room_id, provider, max(entry["seq"] for entry in pending), paths)
        return state

    async def export_room(self, room_id, revision):
        self._available()
        if self.store.snapshot(room_id, events=False)["room"]["mode"] not in PROJECT_MODES:
            raise RoomError("project_unavailable")
        if self.store.pending_withdrawal_restores(room_id) and not self._finish_withdrawals(room_id):
            raise RoomError("task_withdrawal_pending")
        from .artifact_export import export_project, ArtifactExportError
        try:
            project = self._project(room_id)
            current = project.snapshot()
            # A binary file has no text in the snapshot; its exact bytes come
            # from the same immutable revision.
            binary = [file["path"] for file in current["files"] if file.get("text") is False]
            payloads = {}
            for offset in range(0, len(binary), 16):
                payloads.update(project.raw_files_for_paths(binary[offset:offset + 16], revision=current["revision"]))
            return export_project(current, expected_revision=revision, binaries=payloads)
        except (ArtifactExportError,ProjectWorkspaceError) as error:
            raise RoomError(error.code) from None

    async def _guard_continue_availability(self, members, policy, user):
        """_guard_objective_availability for a continue. On the user's own
        continue, a partner whose login cannot be read right now is set aside
        like one that is out of quota. It used to end the whole continue, so
        one unreadable login kept every other partner from being tried and
        the user's message never arrived. What the host starts by itself
        still waits for the login to be read."""
        try:
            return await self._guard_objective_availability(members, policy)
        except RoomError as error:
            if not user or error.code != "agent_quota_unconfirmed" or self.partner_manager is None:
                raise
            unreadable = [member for member in members
                          if self.partner_manager.get(member)["availability"].get("reason") == "account_identity_unknown"]
            rest = [member for member in members if member not in unreadable]
            if not unreadable or not rest:
                raise
        return sorted(set(await self._guard_objective_availability(rest, policy)) | set(unreadable))

    def _user_word_reaches(self, error, members):
        """The user said go on, and by what this host reads nobody can work.
        This host only holds the partners in one room: a reading is not a
        reason to keep the user's word from them. They are handed the work,
        and each partner's own provider answers in the room, as it would in
        its own terminal. Returns the members the word reaches.

        A spending cap is the user's own earlier word about their money: the
        availability guard holds it against a named partner too. What the
        host continues by itself reaches nobody."""
        if (self.partner_manager is None or _BY_HOST.get() or error.code not in _QUOTA_REFUSALS):
            return []
        reached = []
        for member in members:
            try:
                self.partner_manager.get(member)
            except PartnerError:
                continue
            self._user_named[partner_of(member)] = time.monotonic() + _USER_NAMED_SECONDS
            reached.append(member)
        return reached

    async def _guard_objective_availability(self, members, policy):
        from .execution_policy import normalized_policy, ExecutionPolicyError
        try:
            policy = normalized_policy(policy)
        except ExecutionPolicyError:
            raise RoomError("invalid_execution_policy") from None
        if policy is None or not policy["quota_failover"]:
            await self._guard_availability(members)
            return []
        usable = False
        blocked = []
        for member in members:
            try:
                await self._guard_availability([member])
                usable = True
            except RoomError as error:
                if error.code != "agent_quota_exhausted":
                    raise
                blocked.append(member)
        if not usable:
            raise RoomError("all_partners_quota_exhausted")
        return blocked

    async def read_run(self, room_id, run_id, *, compact=False):
        self._available()
        result = self.store.read_run(room_id,run_id)
        return room_projection.compact_run(result, room_id) if compact else result

    async def read_delivery_file(self, room_id, *, run_id, revision, digest, path, sha256):
        self._available()
        snapshot = self._snapshot(room_id)
        if snapshot["room"]["mode"] not in PROJECT_MODES:
            raise RoomError("project_unavailable")
        run = next((run for run in snapshot["runs"] if run["id"] == run_id), None)
        if run is None or run["revision"] != revision or run["digest"] != digest:
            raise RoomError("objective_binding_changed")
        if self.store.run_result_files(room_id, run_id).get(path) != sha256:
            raise RoomError("objective_binding_changed")
        workspace = self._project(room_id)
        project, actual_digest = project_state(workspace, revision)
        if actual_digest != digest:
            raise RoomError("objective_binding_changed")
        if snapshot["room"]["mode"] == "native_project":
            files = workspace.files_for_paths([path], revision=revision)
            file = files[0] if files else None
        else:
            file = next((file for file in project["files"] if file["path"] == path), None)
            if file is not None and isinstance(workspace, FolderWorkspace):
                # A folder's summary holds no text: read only this file's.
                file = workspace.files_for_paths([path], revision=revision)[0]
        if file is not None and file["sha256"] == sha256 and file.get("text") is False:
            # An exact binary delivery (an image, a build asset) is not text to read.
            raise RoomError("project_binary_file")
        if (file is None or file["sha256"] != sha256 or not isinstance(file.get("content"), str)
                or hashlib.sha256(file["content"].encode("utf-8")).hexdigest() != sha256):
            raise RoomError("objective_binding_changed")
        return {"run_id": run_id, "revision": revision, "digest": digest, "path": path,
                "sha256": sha256, "content": file["content"]}

    @staticmethod
    def _media_reference_path(reference):
        if not isinstance(reference, str) or not reference or len(reference) > 8192 or "\0" in reference:
            raise RoomError("media_invalid_path")
        try:
            parsed = urlsplit(reference)
        except ValueError:
            raise RoomError("media_invalid_path") from None
        if parsed.scheme and parsed.scheme != "file" or parsed.netloc not in {"", "localhost"}:
            raise RoomError("media_unsafe_path")
        value = unquote(parsed.path)
        if not value or "\0" in value or "\\" in value:
            raise RoomError("media_invalid_path")
        return Path(value)

    def _room_media_sources(self, room_id, *, snapshot=None, include_documents=True):
        """Use published room records, not a recursive search for project assets."""
        snapshot = self.store.snapshot(room_id) if snapshot is None else snapshot
        run_id = (snapshot.get("current_run") or {}).get("id")
        roles = self.store.job_roles(room_id)
        native = {item["job_id"]: item for item in snapshot["native_executions"]}
        finished = {item["id"]: item["status"] for item in snapshot["jobs"]}
        events = snapshot["events"]
        step = (snapshot.get("objective") or {}).get("next_step") or {}
        history = self.store.media_history(room_id)
        current_tasks = (snapshot.get("team") or {}).get("tasks", [])
        tasks = {(task["run_id"], task["id"]): task for task in history["tasks"]}
        tasks.update({(run_id, task["id"]): task for task in current_tasks})
        def native_delivery(job_id):
            observation = native.get(job_id, {})
            return (snapshot["room"]["mode"] == "native_project" and finished.get(job_id) == "completed"
                    and observation.get("status") == "completed")

        # Index the timeline once. In a long room the same carried task may
        # appear in hundreds of runs; rescanning every event for each copy
        # stalls both media discovery and unrelated reads sharing the GIL.
        completions, publications, checkpoint_finishes = {}, {}, {}
        native_completions = set()
        for event in events:
            kind, job_id = event["kind"], event.get("job_id")
            role = roles.get(job_id, {})
            if (kind == "objective_checkpoint_finished" and event.get("decision") == "complete"
                    and event.get("code") is None):
                completions[(event.get("objective_id"), event.get("run_id"))] = event
            elif kind == "team_command":
                if event.get("command") == "review":
                    key = (event.get("run_id"), event.get("task_id"),
                           role.get("result_version"), role.get("assignment_epoch"))
                    publications[key] = max(publications.get(key, event["seq"]), event["seq"])
                elif event.get("command") == "complete" and native_delivery(job_id):
                    native_completions.add((event.get("run_id"), event.get("task_id"),
                                            event.get("sender"), role.get("result_version")))
            elif kind == "job_finished" and role.get("phase") == "checkpoint":
                checkpoint_finishes.setdefault(role.get("run_id"), []).append((event["seq"], job_id))
        completion_by_run = {event["run_id"]: event for event in completions.values()}

        def task_source(task, source_run):
            # A carried report keeps its actual source. Reading its delivered
            # files must not depend on today's draft permission or model choice.
            origin, origin_run, visited = task, source_run, {source_run}
            while origin.get("inherited_from_run"):
                previous = origin["inherited_from_run"]
                if previous in visited:
                    break
                visited.add(previous)
                prior = tasks.get((previous, task["id"]))
                if prior is None or any(prior.get(key) != origin.get(key) for key in ("result", "result_version", "owner")):
                    break
                origin, origin_run = prior, previous
            source = {"run_id": origin_run, "task_id": task["id"], "result_version": task["result_version"]}
            accepted = task["status"] in {"accepted", "self_checked"}
            completed = completion_by_run.get(source_run)
            publication = publications.get((source_run, task["id"], task["result_version"], task["assignment_epoch"]))
            if accepted and (publication is not None or completed):
                source["delivery"] = {"run_id": source_run,
                    "seq": max(([publication] if publication is not None else []) + ([completed["seq"]] if completed else []))}
            external = accepted and (origin_run, task["id"], origin["owner"], task["result_version"] - 1) in native_completions
            return source, external

        texts, roots = [], []
        seen_tasks = set()
        for task in [*current_tasks, *(task for task in history["tasks"]
                      if task["run_id"] != run_id and task["status"] in {"accepted", "self_checked"})]:
            # The user withdrew this task: whatever it reported is not a result to preview.
            if isinstance(task.get("result"), str) and task["status"] != "withdrawn":
                source, external = task_source(task, task["run_id"])
                key = (source["run_id"], task["id"], task["result_version"], task["result"])
                if key in seen_tasks:
                    continue
                if task["status"] in {"accepted", "self_checked"}:
                    seen_tasks.add(key)
                texts.append((task["result"], source, external))

        seen_checkpoints = set()
        checkpoints = [{"run_id": run_id, "objective_id": (snapshot.get("objective") or {}).get("id"),
                        "summary": step.get("summary")} , *history["checkpoints"]]
        for checkpoint in checkpoints:
            source_run = checkpoint["run_id"]
            if not isinstance(checkpoint.get("summary"), str) or source_run in seen_checkpoints:
                continue
            seen_checkpoints.add(source_run)
            source = {"run_id": source_run}
            completed = completions.get((checkpoint["objective_id"], source_run))
            if completed:
                source["delivery"] = {"run_id": source_run, "seq": completed["seq"]}
            author = next((job_id for seq, job_id in reversed(checkpoint_finishes.get(source_run, []))
                           if completed and seq < completed["seq"]), None)
            texts.append((checkpoint["summary"], source, bool(completed and native_delivery(author))))
        if snapshot["room"]["mode"] in PROJECT_MODES:
            try:
                workspace = self._project(room_id)
                project = project_metadata(workspace)
                documents = [file for file in project["files"] if include_documents
                             and file["path"].lower().endswith((".md", ".markdown"))]
                if isinstance(workspace, FolderWorkspace):
                    # A folder's summary holds no text: read only its documents'.
                    names = [file["path"] for file in documents if file.get("content_available")]
                    documents = [file for offset in range(0, len(names), 16)
                                 for file in workspace.files_for_paths(names[offset:offset + 16], revision=project["revision"])]
            except ProjectWorkspaceError:
                project, documents = {"files": [], "source": None}, []
            if (project.get("source") or {}).get("path"):
                roots.append(Path(project["source"]["path"]))
            for file in documents:
                if isinstance(file.get("content"), str):
                    texts.append((file["content"], {"run_id": run_id, "revision": project["revision"],
                        "document_path": file["path"], "document_sha256": file["sha256"]}, False))
        for member in _sessions(snapshot):
            state = self.store.native_workspace(room_id, member["id"])
            if state:
                roots.append(Path(state["project"]))
        return snapshot, texts, list(dict.fromkeys(roots))

    @staticmethod
    def _media_asset(room_id, path, reference, source, *, expected_sha256=None):
        stream, metadata = room_media.open_verified(path, expected_sha256)
        stream.close()
        identifier = hashlib.sha256(json.dumps([room_id, str(path), metadata["sha256"]],
            ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()
        return {"id": identifier, "name": metadata["name"], "path": reference,
            "kind": metadata["kind"], "mime": metadata["mime"], "bytes": metadata["bytes"],
            "sha256": metadata["sha256"], "available": True, "reference_aliases": [reference],
            "source": source, "review_kind": None, "verified": False, "_path": str(path)}

    @staticmethod
    def _merge_media_reference(asset, reference, source):
        if reference not in asset["reference_aliases"]:
            asset["reference_aliases"].append(reference)
        delivery = source.get("delivery")
        if delivery and delivery["seq"] > asset["source"].get("delivery", {}).get("seq", -1):
            asset["source"] = {**asset["source"], "delivery": delivery}

    def _room_media_assets(self, room_id, *, sources=None):
        _, texts, roots = self._room_media_sources(room_id) if sources is None else sources
        assets = {}
        references = [(room_media.local_references(text), source, external) for text, source, external in texts]
        # One observation per exact authorized candidate in this view. Nothing
        # survives the request, and opening an asset still verifies it afresh.
        observed = {}
        for entry in self.store.room_attachments(room_id):
            item = {**entry, "available": True}
            try:
                stream, _ = room_media.open_verified(entry["_path"], entry["sha256"])
                stream.close()
            except room_media.MediaError:
                item["available"] = False
            assets[item["id"]] = item
        for links, source, external in references:
            for reference in links:
                try:
                    relative = self._media_reference_path(reference)
                except RoomError:
                    continue
                candidates = []
                if external and relative.is_absolute():
                    # An accepted native delivery names this exact readable file,
                    # not a new directory grant. Never enumerate its neighbours.
                    candidates.append(relative)
                for root in roots:
                    base = Path(source.get("document_path", ".")).parent
                    path = Path(os.path.abspath(relative if relative.is_absolute() else root / base / relative))
                    try:
                        path.relative_to(root)
                    except ValueError:
                        continue
                    candidates.append(path)
                for path in dict.fromkeys(candidates):
                    if path not in observed:
                        try:
                            observed[path] = self._media_asset(room_id, path, reference, source)
                        except room_media.MediaError:
                            observed[path] = None
                    verified = observed[path]
                    if verified is None:
                        continue
                    item = {**verified, "path": reference, "reference_aliases": [reference], "source": source}
                    if item["id"] in assets:
                        self._merge_media_reference(assets[item["id"]], reference, source)
                        continue
                    same = next((known for known in assets.values() if known["sha256"] == item["sha256"]
                                 and reference in known["reference_aliases"]), None)
                    if item["id"] in assets or same:
                        known = assets.get(item["id"]) or same
                        self._merge_media_reference(known, reference, source)
                    else:
                        assets[item["id"]] = item
        # A relative link can name an already discovered exact external file.
        # This adds an alias only; it never opens a directory from report prose.
        suffixes = {}
        for item in assets.values():
            parts = Path(item["_path"]).parts
            for offset in range(len(parts)):
                suffixes.setdefault(parts[offset:], []).append(item)
        for links, source, _ in references:
            for reference in links:
                try:
                    relative = self._media_reference_path(reference)
                except RoomError:
                    continue
                if relative.is_absolute() or ".." in relative.parts:
                    continue
                for item in suffixes.get(relative.parts, ()):
                    self._merge_media_reference(item, reference, source)
        return list(assets.values())

    @staticmethod
    def _public_media_asset(asset):
        return {key: value for key, value in asset.items() if not key.startswith("_")}

    async def list_room_media(self, room_id):
        self._available()
        sources = await asyncio.to_thread(self._room_media_sources, room_id)
        assets = await asyncio.to_thread(self._room_media_assets, room_id, sources=sources)
        latest_user_seq = max((event["seq"] for event in sources[0]["events"]
            if event.get("sender") == "user" and event["kind"] in {"message", "objective_decision"}), default=0)
        return {"assets": [self._public_media_asset(item) for item in assets], "latest_user_seq": latest_user_seq}

    async def resolve_room_media(self, room_id, reference):
        path = self._media_reference_path(reference)
        assets = await asyncio.to_thread(self._room_media_assets, room_id)
        matches = [item for item in assets if reference in item["reference_aliases"]
                   or path.is_absolute() and os.path.abspath(path) == item["_path"]]
        if len(matches) != 1:
            raise RoomError("media_ambiguous_reference" if matches else "media_not_found")
        return {"asset": self._public_media_asset(matches[0])}

    async def attach_room_media(self, room_id, *, path, reference, sha256, source):
        """User-only exact-file registration; a link never grants a directory."""
        self._available()
        if (not isinstance(source, dict) or set(source) != {"run_id", "task_id", "result_version"}
                or not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256)
                or not isinstance(path, str) or not Path(path).is_absolute()):
            raise RoomError("media_invalid_path")
        self._media_reference_path(reference)
        run = self.store.read_run(room_id, source["run_id"])
        task = next((task for task in run["team"]["tasks"] if task["id"] == source["task_id"]), None)
        if (task is None or type(source["result_version"]) is not int
                or task["result_version"] != source["result_version"] or not isinstance(task.get("result"), str)
                or reference not in room_media.local_references(task["result"])):
            raise RoomError("media_binding_changed")
        try:
            item = await asyncio.to_thread(self._media_asset, room_id, Path(path), reference,
                {**source, "result_sha256": hashlib.sha256(task["result"].encode()).hexdigest()}, expected_sha256=sha256)
        except room_media.MediaError as error:
            raise RoomError(error.code) from None
        self.store.save_room_attachment(room_id, item)
        return {"asset": self._public_media_asset(item)}

    async def access_room_media(self, room_id, asset_id, sha256):
        self._available()
        assets = await asyncio.to_thread(self._room_media_assets, room_id)
        item = next((item for item in assets if item["id"] == asset_id), None)
        if item is None:
            raise RoomError("media_not_found")
        if item["sha256"] != sha256 or not item["available"]:
            raise RoomError("media_changed")
        return item

    def open_room_media(self, room_id, asset):
        # Deletion invalidates existing access URLs, even before they expire.
        self.store.room_attachments(room_id)
        return room_media.open_verified(asset["_path"], asset["sha256"])

    async def preview_room(self, room_id, revision, path):
        self._available()
        if type(revision) is not int or revision < 0 or not isinstance(path,str) or not path.endswith(".svg"):
            raise RoomError("svg_preview_unavailable")
        if self.store.snapshot(room_id, events=False)["room"]["mode"] not in PROJECT_MODES:
            raise RoomError("project_unavailable")
        from .svg_preview import svg_preview, SVGPreviewError
        try:
            workspace = self._project(room_id)
            project = project_metadata(workspace)
            if project["revision"] != revision:
                raise RoomError("project_revision_conflict")
            file = next((item for item in project["files"] if item["path"] == path),None)
            if file is not None and isinstance(workspace, FolderWorkspace):
                # A folder's summary holds no text: read only this file's.
                file = workspace.files_for_paths([path], revision=revision)[0]
            if (file is None or not isinstance(file.get("content"), str)
                    or hashlib.sha256(file["content"].encode()).hexdigest() != file["sha256"]):
                raise RoomError("svg_preview_unavailable")
            return {**svg_preview(file["content"]),"revision":revision,"path":path}
        except (SVGPreviewError,ProjectWorkspaceError) as error:
            raise RoomError(error.code) from None

    def _schedule_quota_handoff(self, room_id, snapshot=None):
        """Schedule once per bound failure, never from error text or account guesses."""
        if self._closed or room_id in self._captures:
            return
        if snapshot is None:
            snapshot = self.store.snapshot(room_id, events=False)  # Run each watchdog tick: no timeline needed.
        objective = snapshot.get("objective") or {}
        policy = objective.get("execution_policy") or {}
        if (snapshot["room"]["lifecycle_state"] != "active"
                or objective.get("status") == "paused" or policy.get("mode") != "autonomous" or not policy.get("quota_failover")
                or any(item["status"] in {"queued", "working"} for item in snapshot["jobs"] + snapshot["executions"])):
            return
        candidates = self.store.native_partial_recovery_candidates(room_id)
        quota = [item for item in candidates if item.get("requires_quota_failure_audit")]
        if not quota:
            checkpoint = self.store.native_quota_checkpoint_candidate(room_id)
            if checkpoint is None:
                return
            candidates, quota = [checkpoint], [checkpoint]
        sources = {item["job_id"] for item in quota}
        # Another blocked task never holds the handoff: it keeps its place and
        # waits (for the user, or for the room's own re-split) while the
        # exhausted partner's work moves on.
        if any(not item.get("requires_quota_failure_audit") and item.get("phase") not in {"checkpoint", "checkpoint_review"}
               and item.get("peer_failure_job_id") not in sources for item in candidates):
            return
        run = snapshot["current_run"]
        binding = {"run_id": run["id"], "revision": quota[0]["binding"]["revision"], "digest": quota[0]["binding"]["digest"]}
        availability = []
        if self.partner_manager is not None:
            exhausted = {item["provider"] for item in quota}
            for member in snapshot["members"]:
                if member["id"] in exhausted:
                    continue
                profile = self.partner_manager.get(member["id"])
                state = profile["availability"]
                # Retry when dispatch facts change, never merely because a
                # timer or a new checked_at timestamp elapsed.
                availability.append([member["id"], profile["adapter"], profile["enabled"],
                    profile["lifecycle_state"], state["state"], state.get("reason")])
        returned = sorted({item["provider"] for item in quota
                           if self._quota_source_back(snapshot, item["provider"], item["job_id"])})
        key = hashlib.sha256(json.dumps([binding, candidates, availability, returned], sort_keys=True).encode()).hexdigest()
        previous = self._quota_handoffs.get(room_id)
        if previous and previous["key"] == key:
            # Same failed evidence cannot spin an automatic retry loop. While no
            # partner has quota, recheck accounts the way the quota wait does,
            # so the source's own reset or a peer's brings the task back.
            if (previous["state"] == "blocked" and previous["reason"] == "agent_quota_exhausted"
                    and self.partner_manager is not None and self.invoke is None
                    and self.clock() - previous["checked_at"] >= _QUOTA_WAIT_RECHECK_SECONDS):
                previous["checked_at"] = self.clock()
                refresh = asyncio.create_task(self._refresh_quota_handoff_partners(
                    [member["id"] for member in snapshot["members"]]))
                refresh.add_done_callback(self._worker_done)
            return
        task = self._quota_handoff_tasks.get(room_id)
        if task is not None and not task.done():
            return
        status = {"key": key, "run_id": run["id"], "source_job_id": quota[0]["job_id"], "state": "pending", "reason": None,
                  "checked_at": self.clock()}
        self._quota_handoffs[room_id] = status
        task = asyncio.create_task(self._automatic_quota_handoff(room_id, status, binding))
        self._quota_handoff_tasks[room_id] = task
        task.add_done_callback(self._worker_done)

    def _look_for_reviewer(self, room_id, snapshot):
        """A result nobody here could review: see again whether somebody can now.

        Nothing in the room moves then, so nothing else would hand the review out once the user adds
        a partner, lets this one work on more at once, or its account has room again."""
        team = snapshot.get("team") or {}
        if (team.get("phase") != "working" or (snapshot.get("objective") or {}).get("status") == "paused"
                or any(item["status"] in {"queued", "working"} for item in snapshot["jobs"] + snapshot["executions"])
                or not any(task["status"] == "review" and not task.get("reviewer") for task in team["tasks"])):
            self._reviewer_checks.pop(room_id, None)
            return
        last = self._reviewer_checks.get(room_id)
        if last is None or self.clock() - last >= _REVIEWER_RECHECK_SECONDS:
            self._reviewer_checks[room_id] = self.clock()
            self._wake(room_id)

    async def _refresh_quota_handoff_partners(self, providers):
        try:
            await self.partner_manager.refresh_availability(providers)
        except (PartnerError, OSError, ValueError):
            pass  # The next recheck tries again.

    def _end_cut_off_calls(self, snapshot, events=None):
        """A host that was killed mid-call wrote no cleanup for the call it cut
        off, and the process that call launched may have outlived it. The new
        host ends that process by its recorded ID and confirms the cleanup
        itself, so the room can continue instead of waiting for ever. A call
        claimed before processes were recorded proves nothing and is left."""
        events = snapshot["events"] if events is None else events
        settled = {event["job_id"] for event in events if event["kind"] == "job_cleanup"}
        claims = {event["job_id"]: event for event in events if event["kind"] == "job_claimed"}
        launched = {event["job_id"]: event for event in events if event["kind"] == "native_process_started"}
        for job in snapshot["jobs"]:
            if (job["status"] != "interrupted" or job["error"] != "service_restarted" or job["id"] in settled
                    or (claims.get(job["id"]) or {}).get("process_tracked") is not True):
                continue
            process = launched.get(job["id"])
            if process is not None:
                last = self._late_cleanup_checks.get(("cut_off", job["id"]))
                if last is not None and self.clock() - last < 2:
                    continue
                self._late_cleanup_checks[("cut_off", job["id"])] = self.clock()
                try:
                    if native_adapters.end_orphaned(process["pid"], process["created_at"]):
                        continue  # Still ending: look again on the next pass.
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                    continue
            self.store.record_job_cleanup(job["id"], confirmed=True)
            if process is not None and self.partner_manager is not None:
                # A pay-per-use call that was launched was charged for what it
                # had done, and its usage died with the host: counted as a call
                # with no reported usage, never as free.
                try:
                    self.partner_manager.record_api_spend(job["provider"], None)
                except (PartnerError, OSError, ValueError, TypeError, KeyError):
                    pass

    def _confirm_late_cleanup(self, room_id, snapshot):
        """A call cancelled while the service shut down can record cleanup as
        unconfirmed before its own receipt is written. That receipt, bound to
        the call's session and written after the call was claimed, is the
        adapter's proof that its processes are gone."""
        if snapshot["room"]["mode"] != "native_project":
            return
        # The watchdog reads rooms without their timelines; only these kinds matter here.
        events = (snapshot["events"] if snapshot.get("events") is not None
                  else self.store.events_of_kinds(room_id, _LATE_CLEANUP_EVENT_KINDS))
        self._end_cut_off_calls(snapshot, events)
        confirmed = {event["job_id"] for event in events if event["kind"] == "job_cleanup" and event.get("cleanup_confirmed") is True}
        unconfirmed = {event["job_id"] for event in events if event["kind"] == "job_cleanup" and event.get("cleanup_confirmed") is False}
        claims = {event["job_id"]: event for event in events if event["kind"] == "job_claimed"}
        directory = self.workspace.parent / "native-receipts" / room_id
        for job in snapshot["jobs"]:
            if (job["status"] not in {"unknown", "interrupted", "cancelled"} or job["id"] in confirmed
                    or job["id"] not in unconfirmed or job["id"] not in claims):
                continue
            last = self._late_cleanup_checks.get(job["id"])
            if last is not None and self.clock() - last < 60:
                continue
            self._late_cleanup_checks[job["id"]] = self.clock()
            sessions = {event["session_id"] for event in events if event["kind"] == "native_session_cleanup_identity"
                        and event.get("job_id") == job["id"] and event.get("confirmed") is True and event.get("session_id")}
            claimed_at = claims[job["id"]]["created_at"]
            # A later call by the same partner could reuse the session and write its own receipt.
            if len(sessions) != 1 or any(event["kind"] == "job_claimed" and event.get("sender") == job["provider"]
                                         and event["created_at"] > claimed_at for event in events):
                continue
            session = next(iter(sessions))
            matches = []
            try:
                receipts = [path for path in directory.iterdir() if path.suffix == ".jsonl" and not path.is_symlink()
                            and path.is_file() and path.stat().st_mtime >= claimed_at]
            except OSError:
                continue
            for path in receipts:
                try:
                    with path.open("rb") as stream:
                        line = stream.readline(4097)
                    record = json.loads(line) if len(line) <= 4096 else None
                except (OSError, ValueError):
                    continue
                if isinstance(record, dict) and record.get("type") == "kimi_native_turn" and record.get("session_id") == session:
                    matches.append(record)
            if len(matches) == 1 and matches[0].get("cleanup_confirmed") is True:
                self.store.record_job_cleanup(job["id"], confirmed=True)

    def _settle_clean_stop(self, room_id):
        """A call whose failure stopped the room as unconfirmed, with no
        dedicated recovery, left its private tree unchanged: record it as an
        ordinary failed call so the same board can continue. A quota refusal
        also retires that partner."""
        candidate = self.store.clean_stop_candidate(room_id)
        if candidate is None or self._closed:
            return
        job = {"id": candidate["job_id"], "room_id": room_id, "provider": candidate["provider"],
               "team": {"job_phase": candidate["phase"], "task_id": candidate["task_id"]}}
        audit = self._quota_stop_audits.setdefault(candidate["job_id"], {"at": self.clock(), "clean": None})
        # The same pause as the automatic continue, so dedicated recoveries and
        # cleanup receipts settle before the tree is judged.
        if self.clock() - audit["at"] < _AUTO_CONTINUE_DELAY_SECONDS:
            return
        if audit["clean"] is None:
            audit["clean"] = self._tree_unchanged(job, candidate["own_paths"])
        if not audit["clean"]:
            return
        settled = self.store.settle_clean_stop(room_id, candidate["job_id"])
        if settled is None or settled["reason"] != "subscription_limit_reached":
            return  # The generic automatic continue picks up an ordinary stop.
        self._retire_quota(room_id, settled["provider"], "subscription_limit_reached")
        task = asyncio.create_task(self._resume_after_quota_wait(room_id, settled["run_id"]))
        task.add_done_callback(self._worker_done)

    def _schedule_auto_continue(self, room_id, snapshot):
        """Press 继续 for the user on a stop that 继续 would fix (stop_policy)."""
        objective, team = snapshot.get("objective") or {}, snapshot.get("team") or {}
        if (self._closed or snapshot["room"]["lifecycle_state"] != "active"
                or (objective.get("execution_policy") or {}).get("mode") != "autonomous"
                or any(item["status"] in {"queued", "working"} for item in snapshot["jobs"] + snapshot["executions"])):
            self._auto_continues.pop(room_id, None)
            return
        if objective.get("status") == "needs_user" and (objective.get("next_step") or {}).get("origin") == "task_block":
            code = "task_block"
        # Quitting the app leaves the team cancelled; the stop code, not the
        # phase, tells it apart from the user's own stop.
        elif (objective.get("status") in {"stopped", "interrupted"}
              and team.get("phase") in {"stopped", "unknown", "interrupted", "cancelled"}
              and (continues_automatically(team.get("stop_reason")) or continues_after_recovery_audit(team.get("stop_reason")))):
            code = team["stop_reason"]
        else:
            self._auto_continues.pop(room_id, None)
            return
        refused = (self.store.stop_refused_by(room_id)
                   if code != "task_block" and team.get("stop_reason") in _ACCOUNT_REFUSAL_STOPS else None)
        # A partner whose own account refused the call leaves the objective, and the
        # host continues without it; with nobody to carry on, the stop is the user's.
        if refused is not None and not self.store.retire_refused_account(room_id, refused):
            self._auto_continues.pop(room_id, None)
            return
        key = (snapshot["current_run"]["id"], code)
        state = self._auto_continues.get(room_id)
        if state is None or state["key"] != key:
            self._auto_continues[room_id] = {"key": key, "at": self.clock(), "task": None, "delay": None, "refused": None}
            return
        if state["delay"] is None:
            # Counted per task, not per board state: each continue may start a new run, and
            # a stop that reads differently each time is still the same task failing.
            budget = self.store.task_budget(room_id)
            if budget is not None and budget["spent"]:
                self._auto_continues.pop(room_id, None)
                return
            if continues_after_recovery_audit(code):
                scene = self.store.kept_scene(room_id)
                if scene is None or scene["attempts"] >= _KEPT_SCENE_RECOVERIES:
                    self._auto_continues.pop(room_id, None)
                    return
                state["delay"] = _auto_continue_delay(scene["attempts"])
            else:
                state["delay"] = _auto_continue_delay(max(self.store.auto_continue_state(room_id)[1],
                                                          (budget or {}).get("continues", 0)))
        if state["task"] is not None:
            if state["task"].done():
                # It ended without moving the room on (the continue was
                # refused just then, or changed nothing): try again later,
                # and no sooner than quota is looked at again when that is
                # what it was refused for.
                retry = _QUOTA_WAIT_RECHECK_SECONDS if state.get("refused") in _QUOTA_REFUSALS else _AUTO_CONTINUE_RETRY_SECONDS
                state.update(task=None, at=self.clock(), delay=max(state["delay"], retry))
            return
        if self.clock() - state["at"] < state["delay"]:
            return
        state["task"] = asyncio.create_task(self._auto_continue(room_id, key[0], code))
        state["task"].add_done_callback(self._worker_done)

    async def _auto_continue(self, room_id, run_id, code):
        fingerprint, _ = self.store.auto_continue_state(room_id)
        if code == "task_block":
            if self.store.resume_recoverable_block(room_id):
                self.store.note_auto_continued(room_id, fingerprint, code, run_id)
                self._wake(room_id)
            return
        snapshot = self._snapshot(room_id)
        continuation = self._natural_continuation(snapshot)
        if (snapshot["current_run"]["id"] != run_id or not continuation or not continuation["can_send"]
                or continuation["action"] not in self._auto_continue_actions(code)):
            return
        scene = self.store.kept_scene(room_id) if continues_after_recovery_audit(code) else None
        if scene is not None and scene["attempts"] >= _KEPT_SCENE_RECOVERIES:
            return
        budget = self.store.task_budget(room_id)
        if budget is not None and budget["spent"]:
            return
        token = _BY_HOST.set(True)
        try:
            await self._send_natural_action(snapshot, continuation["action"], None, "auto-continue-" + str(uuid4()),
                                            continuation["binding"], None)
        except RoomError as error:
            state = self._auto_continues.get(room_id)
            if state and state["key"] == (run_id, code):
                state["refused"] = error.code
            return
        finally:
            _BY_HOST.reset(token)
        if scene is not None:
            self.store.note_auto_attempt(room_id, scene["scopes"], "scene_recovery", code)
        elif budget is not None:
            self.store.note_auto_attempt(room_id, budget["scopes"], "continue", code)
        self.store.note_auto_continued(room_id, fingerprint, code, run_id)
        self.store.deliver_held_messages(room_id)

    def _quota_wait_applies(self, snapshot):
        """Needs only the room, team and objective, so the watchdog can ask it
        of a room it has not read in full."""
        objective, team = snapshot.get("objective") or {}, snapshot.get("team") or {}
        policy = objective.get("execution_policy") or {}
        return not (self._closed or snapshot["room"]["lifecycle_state"] != "active" or objective.get("status") == "paused"
                    or team.get("phase") != "stopped" or team.get("stop_reason") != "all_partners_quota_exhausted"
                    or policy.get("mode") != "autonomous" or not policy.get("quota_failover"))

    def _schedule_quota_wait(self, room_id, snapshot):
        """Every partner out of quota is a wait, not the end of the objective."""
        if not self._quota_wait_applies(snapshot):
            return
        # Per room, not per run: each continue starts a new run, and keying on
        # the run let a still-exhausted room restart every few seconds.
        previous = self._quota_waits.get(room_id)
        if previous:
            if not previous["task"].done():
                return
            # A real account refresh can confirm recovery before the periodic
            # recheck. Consume each new observation once, without extra polling.
            refreshed = False
            if self.partner_manager is not None:
                for provider in self._recovered_quota_members(snapshot):
                    observed_at = self.partner_manager.get(provider)["availability"].get("observed_at")
                    if type(observed_at) in (int, float) and previous["checked_at"] < observed_at <= self.clock():
                        refreshed = True
                        break
            if not refreshed and self.clock() - previous["checked_at"] < _QUOTA_WAIT_RECHECK_SECONDS:
                return
        task = asyncio.create_task(self._resume_after_quota_wait(room_id, snapshot["current_run"]["id"]))
        self._quota_waits[room_id] = {"checked_at": self.clock(), "task": task,
                                      "evidence_free_at": (previous or {}).get("evidence_free_at")}
        task.add_done_callback(self._worker_done)

    def _quota_returned(self, providers, refused_at=None):
        """Positive evidence that a partner can work again: a confirmed available
        state, or fresh usage windows with room left. Kimi is never blocked by
        the account gate, so an unblocked state alone proves nothing.

        refused_at maps a partner to when its provider refused for quota. A
        provider may refuse while its usage still shows room, so after a refusal
        only evidence read since, and a usage window reset since, count."""
        refused_at = refused_at or {}
        for provider in providers:
            try:
                profile = self.partner_manager.get(provider)
            except PartnerError:
                continue
            since = refused_at.get(provider)
            availability = profile["availability"]
            if availability["state"] == "available" and (since is None or (availability.get("observed_at") or 0) > since):
                return True
            quota = (profile.get("account") or {}).get("quota") or {}
            windows = [row for row in quota.get("windows") or [] if isinstance(row, dict)
                       and type(row.get("used_percent")) in (int, float)]
            if quota.get("stale") is not False or not windows:
                continue
            room_left = all(row["used_percent"] < 100 for row in windows)
            if since is None:
                if room_left:
                    return True
                continue
            if (quota.get("checked_at") or 0) <= since:
                continue
            key = (provider, since)
            if not room_left:
                # Usage read as full after the refusal: the next reading with room is a reset.
                self._refusal_resets[key] = since
                continue
            # The refusal came while usage still showed room: wait for that window's reset,
            # or without a known reset, as long as the hourly evidence-free retry. Set
            # only once, in one step: a display read on a thread asks this too.
            resets = [row["resets_at"] for row in windows
                      if type(row.get("resets_at")) in (int, float) and row["resets_at"] > since]
            if self.clock() >= self._refusal_resets.setdefault(key, min(resets) if resets else since + 3600):
                return True
        return False

    async def _resume_after_quota_wait(self, room_id, run_id):
        """Continue the same board the way the user's 继续 would, once a partner is back."""
        snapshot = self._snapshot(room_id)
        continuation = self._natural_continuation(snapshot)
        if (snapshot["current_run"]["id"] != run_id or not continuation or not continuation["can_send"]
                or (snapshot.get("objective") or {}).get("status") == "paused"):
            return
        if self.partner_manager is not None:
            retired_partners = (snapshot.get("objective") or {}).get("retired_partners") or {}
            # A partner whose own account refused it is not waited for: its account does not
            # come back by itself, and reading as available proves nothing about that.
            retired = [provider for provider, item in retired_partners.items() if item.get("reason") != PARTNER_ACCOUNT_REFUSED]
            if self.invoke is None:
                await self.partner_manager.refresh_availability(retired)
            refused_at = {provider: item.get("at") for provider, item in retired_partners.items()
                          if item.get("reason") in {"subscription_limit_reached", "agent_quota_exhausted"}
                          and type(item.get("at")) in (int, float)}
            if not self._quota_returned(retired, refused_at):
                wait = self._quota_waits.get(room_id) or {}
                # Without any usage evidence, try at most hourly rather than never.
                if wait.get("evidence_free_at") is not None and self.clock() - wait["evidence_free_at"] < 3600:
                    return
                if any(self._usage_known(provider) for provider in retired):
                    return
                wait["evidence_free_at"] = self.clock()
        token = _BY_HOST.set(True)
        try:
            await self._send_natural_action(snapshot, continuation["action"], None, "quota-wait-" + str(uuid4()),
                                            continuation["binding"], None)
        except RoomError:
            return  # Still exhausted, or the room changed; a later recheck decides again.
        finally:
            _BY_HOST.reset(token)
        self.store.note_quota_wait_resumed(room_id, run_id)
        self.store.deliver_held_messages(room_id)

    def _usage_known(self, provider):
        try:
            quota = (self.partner_manager.get(provider).get("account") or {}).get("quota") or {}
        except PartnerError:
            return False
        return quota.get("stale") is False and bool(quota.get("windows"))

    async def _automatic_quota_handoff(self, room_id, status, binding):
        status["state"] = "in_progress"
        try:
            snapshot = await asyncio.to_thread(self._snapshot, room_id)
            if not snapshot["current_run"].get("native_quota_failure"):
                raise RoomError(snapshot["current_run"].get("native_recovery_reason") or "native_recovery_diagnostic_unconfirmed")
            if snapshot["current_run"].get("native_recovery_kind") == "native_quota_checkpoint":
                await self._resume_quota_checkpoint(room_id, binding)
            else:
                await self._recover_native(room_id, str(uuid4()), **binding, source="system")
            status["state"] = "complete"
        except asyncio.CancelledError:
            status.update(state="blocked", reason="cancelled")
            raise
        except (RoomError, ProjectWorkspaceError, native_workspace.NativeWorkspaceError) as error:
            status.update(state="blocked", reason=error.code)
        except (OSError, ValueError):
            status.update(state="blocked", reason="native_recovery_diagnostic_unconfirmed")

    def _wake(self, room_id):
        # Handing out work reads the room once per partner it settles.
        with self._one_action(room_id):
            self._wake_room(room_id)

    def _wake_room(self, room_id):
        if self._closed or room_id in self._captures:
            return
        if self._resumable:
            # Before anything else reads the room: its calls are still running.
            self._resume_detached_calls(room_id)
        self._resume_partner_operations()
        self._schedule_quota_handoff(room_id)
        current = self.store.snapshot(room_id)
        if current["room"]["lifecycle_state"] != "active":
            return
        configuration = current["runtime_configuration"]
        if (configuration["pending"] and configuration["pending_reason"] is None
                and read_only(current["room"]["work_mode"], current["room"].get("runtime_settings"))
                and not read_only(configuration["desired"]["work_mode"], configuration["desired"]["runtime_settings"])):
            # Recheck every retained owner at the drained boundary, before any
            # normal work can start. A discussion cannot refresh its frozen D.
            for retained in self.store.pending_retained_work(room_id):
                try:
                    state = self.store.native_workspace(room_id, retained["provider"])
                    collected = native_workspace.collect_changes(state["project"], state, retained["paths"], resolved_conflicts=[])
                    actual = self._native_metadata_observation(state, collected, retained["paths"], [])
                    if collected["blocked"] or actual["files"] != retained["observation"]["files"]:
                        raise RoomError("native_recovery_unpublished_changes")
                except (RoomError, native_workspace.NativeWorkspaceError, OSError):
                    self.store.block_dispatch(room_id, retained["provider"], "native_recovery_unpublished_changes")
                    return
        if not self.store.activate_pending_runtime(room_id):
            return
        self._finish_withdrawals(room_id)
        snapshot = self.store.snapshot(room_id)
        for provider, retired in (snapshot.get("objective") or {}).get("retired_partners", {}).items():
            self._retire_quota(room_id, provider, retired["reason"])
        self.store.reconcile_team(room_id)
        self._maybe_execute(room_id)
        self._advance_objective(room_id)
        self.store.reconcile_team(room_id)
        for provider in self.store.member_ids(room_id):
            key = (room_id, provider)
            if key not in self._workers or self._workers[key].done():
                task = asyncio.create_task(self._work(room_id, provider))
                self._workers[key] = task
                task.add_done_callback(self._worker_done)

    def _maybe_execute(self, room_id):
        if self._closed or (room_id in self._executions and not self._executions[room_id].done()):
            return
        snapshot = self.store.snapshot(room_id)
        if (snapshot.get("objective") or {}).get("status") == "paused":
            return
        ready = (snapshot.get("team", {}).get("phase") == "ready_for_user"
                 if snapshot.get("team") else snapshot["room"]["status"] == "completed")
        if snapshot["room"]["mode"] != "python_sandbox" or read_only(snapshot["room"]["work_mode"], snapshot["room"].get("runtime_settings")) or not ready:
            return
        project = self._project(room_id).snapshot()
        if not project["files"]:
            return
        digest = _project_digest(project)
        queued = next((run for run in snapshot["executions"] if run["status"] == "queued"), None)
        reservation = ({**queued, "room_id": room_id, "deadline": snapshot["budget"]["deadline"]} if queued else
                       self.store.reserve_execution(room_id, project["revision"], digest,
                           artifact_files=[{key:file[key] for key in ("path", "sha256", "owner")} for file in project["files"]]))
        if reservation is not None:
            task = asyncio.create_task(self._execute(reservation, project))
            self._executions[room_id] = task
            task.add_done_callback(self._worker_done)

    @staticmethod
    def _execution_result(result):
        statuses = {"completed", "failed", "timed_out", "output_limited", "cancelled", "unknown", "unavailable"}
        if isinstance(result, dict) and result.get("status") == "output_limit":
            result = {**result, "status": "output_limited"}
        if (not isinstance(result, dict) or not isinstance(result.get("status"), str)
                or result["status"] not in statuses):
            result = {"status": "unknown", "reason": "invalid_runner_result", "cleanup_confirmed": False}
        reason = result.get("reason")
        if reason is not None and (not isinstance(reason, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,99}", reason)):
            reason = "runner_reported_failure"
        return {"status": result["status"],
                "exit_code": result.get("exit_code") if type(result.get("exit_code")) is int else None,
                "stdout": _visible(result.get("stdout", "")) if isinstance(result.get("stdout", ""), str) else "",
                "stderr": _visible(result.get("stderr", "")) if isinstance(result.get("stderr", ""), str) else "",
                "truncated": result.get("truncated") is True,
                "cleanup_confirmed": result.get("cleanup_confirmed") is True,
                "reason": reason,
                "report_trust": "untrusted"}

    async def _execute(self, reservation, project):
        room_id, run_id = reservation["room_id"], reservation["id"]
        invoked, result = False, None
        try:
            async with self._execution_lock:
                if not self.store.claim_execution(run_id):
                    return
                remaining = seconds_available(reservation["deadline"], self.clock())
                # No timer of Beanest's own; only the user's deadline applies.
                timeout = remaining
                if timeout is not None and timeout <= 0:
                    result = {"status": "timed_out", "reason": "deadline_exceeded", "cleanup_confirmed": True}
                else:
                    invoked = True
                    result = await self._runner().run(project, timeout=timeout, run_id=run_id)
                    if isinstance(result, dict) and (result.get("exit_code") is not None or "run_id" in result):
                        if (result.get("run_id") != run_id or result.get("revision") != reservation["revision"]
                                or result.get("snapshot_sha256") != reservation["snapshot_sha256"]):
                            result = {"status": "unknown", "reason": "execution_binding_changed",
                                      "cleanup_confirmed": result.get("cleanup_confirmed") is True}
            await self._record_execution(reservation, self._execution_result(result))
        except asyncio.CancelledError:
            # The runner must finish owned container cleanup before returning
            # cancellation. Its explicit cancellation receipt is still checked.
            receipt = getattr(self._runner(), "cancellation_confirmed", None)
            confirmed = not invoked or (callable(receipt) and receipt(run_id) is True)
            self.store.finish_execution(run_id, self._execution_result(
                {"status": "cancelled", "cleanup_confirmed": confirmed}))
            raise
        except Exception:
            confirmed = not invoked or (isinstance(result, dict) and result.get("cleanup_confirmed") is True)
            await self._record_execution(reservation, self._execution_result(
                {"status": "unknown" if invoked else "unavailable", "reason": "execution_failed",
                 "cleanup_confirmed": confirmed}))
        finally:
            if not self._closed:
                self._wake(room_id)

    async def _record_execution(self, reservation, result, *, stale=False):
        room_id = reservation["room_id"]
        try:
            current = self._project(room_id).snapshot()
        except (RoomError, ProjectWorkspaceError):
            # Host completion/cleanup remains evidence even when the artifact
            # head cannot be checked. Unknown association never opens repair.
            result = {**result, "host_status": result["status"], "status": "unknown",
                      "reason": "execution_snapshot_unavailable"}
            self.store.finish_execution(reservation["id"], result)
        else:
            self.store.finish_execution(reservation["id"], result,
                stale=stale or current["revision"] != reservation["revision"],
                current_revision=current["revision"], current_digest=_project_digest(current),
                artifact_files=[{key:file[key] for key in ("path", "sha256", "owner")} for file in current["files"]])
        if result["status"] != "unknown" and result["cleanup_confirmed"]:
            return
        # A user may have queued more work while the immutable version ran.
        # Unknown execution must stop that work too, not merely change a badge.
        self.store.request_stop(room_id, "execution_outcome_unknown")
        workers = [task for (room, _), task in self._workers.items() if room == room_id and not task.done()]
        for task in workers:
            task.cancel()
        pending = (await asyncio.wait(workers, timeout=14))[1] if workers else set()
        self.store.finish_stop(room_id, confirmed=result["cleanup_confirmed"] and not pending,
                               final_status="unknown")

    def _worker_done(self, task):
        held = self._held_jobs.pop(task, None)
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                self._background_error = error.code if isinstance(error, RoomError) else "worker_failed"
                if held is not None and not self._closed:
                    self._settle_abandoned_job(*held)

    def _settle_abandoned_job(self, room_id, job_id):
        """A worker that ended on an error of its own left the call it claimed recorded as
        working, though nothing follows that call any more. Every view reads that record,
        so the room would say a partner works until the next restart. What the call did
        is not known: it is settled as such, like any call whose outcome nobody saw.
        A job the worker had already settled is left as it is (finish_job ignores it)."""
        try:
            self.store.finish_job(job_id, error="invoke_failed", uncertain=True)
        except Exception:
            pass

    def _review_comparison(self, project, snapshot, job, inspected):
        """Supply recorded pre-change contents without duplicating every snapshot."""
        pending = next((event for event in reversed(snapshot["events"])
                        if event["kind"] == "artifact_pending"
                        and event.get("job_id") == job["parent_id"]), None)
        if pending is None:
            return {"available": False, "reason": "no_recorded_parent_change"}
        base = project.snapshot(revision=pending["base_revision"])
        before = {file["path"]: file for file in base["files"]}
        after = {file["path"]: file for file in inspected["files"]}
        files, remaining, complete = [], 40 * 1024, True
        for path in sorted(before.keys() | after.keys()):
            old, new = before.get(path), after.get(path)
            if old is not None and new is not None and old["sha256"] == new["sha256"]:
                continue
            content = old["content"] if old is not None else None
            size = len(json.dumps(content, ensure_ascii=False).encode("utf-8"))
            included = size <= remaining
            files.append({"path": path, "previous_sha256": old["sha256"] if old else None,
                          "sha256": new["sha256"] if new else None,
                          "before_content": content if included else None,
                          "before_content_available": included})
            if included:
                remaining -= size
            else:
                complete = False
        return {"available": True, "complete": complete,
                "base_revision": base["revision"], "review_revision": inspected["revision"],
                "files": files}

    def _prepare_team_workspace(self, job, team):
        self._assign_source_owners(job, team)
        self._grant_taken_files(job, team)

    def _assign_source_owners(self, job, team):
        if job["mode"] != "project_files" or team["phase"] != "working" or job["team"].get("run_number",1) > 1:
            return
        project = self._project(job["room_id"])
        # Initial source assignment is immutable and made once, before any
        # change. A task taken from the pool later, or a quota transfer, gets
        # the exact SHA grant at apply instead (_grant_taken_files), never a
        # rewrite of that ownership commit.
        if project.snapshot()["revision"] > 1:
            return
        owners = {}
        for task in team["tasks"]:
            if not task["owner"]:
                continue  # still in the pool
            for path in task["write_paths"]:
                # Two tasks may list one file: the first holder gets the source
                # assignment and the other is granted it when its work starts.
                owners.setdefault(path, task["owner"])
        if owners:
            try:
                project.assign_source_owners(owners, allowed_owners=self.store.member_ids(job["room_id"]))
            except ProjectWorkspaceError as error:
                # Two calls starting together: the other one already made the assignment.
                if error.code not in {"project_revision_conflict", "project_proposal_conflict"}:
                    raise

    def _grant_taken_files(self, job, team):
        """Let a work call change its own task's files that another partner wrote.

        Whoever is free takes a task, so a file in its scope may belong to a
        partner who wrote it last, in finished or unfinished work, or (selected-
        files mode) was first given the untouched source. The store grants
        those by exact SHA before anything is imported.
        """
        if job["mode"] not in PROJECT_MODES or job["team"]["job_phase"] != "work" or not job["team"]["task_id"]:
            return
        task = next((item for item in team["tasks"] if item["id"] == job["team"]["task_id"]), None)
        if task is None or task["owner"] != job["provider"] or not task["write_paths"]:
            return
        try:
            project = self._project(job["room_id"])
            if hasattr(project, "metadata_for_paths"):
                files = []
                for offset in range(0, len(task["write_paths"]), 16):
                    files += project.metadata_for_paths(task["write_paths"][offset:offset + 16])
                revision = project_metadata(project)["revision"]
            else:
                current = project.snapshot()
                files, revision = current["files"], current["revision"]
            if all(file["owner"] in {None, job["provider"]} for file in files if file["path"] in task["write_paths"]):
                return
        except ProjectWorkspaceError:
            return  # no readable project: the submission is checked at apply as before
        self.store.grant_taken_files(job["id"], files, revision)

    def _folder_context(self, job, *, task=None):
        project = self._project(job["room_id"])
        # Only metadata reaches the prompt (prompt_context): never read the text.
        current = project.metadata_snapshot(revision=job.get("native_base_revision"))
        review_revision = current["revision"]
        if task and job["team"]["job_phase"] == "review" and task.get("result_revision") is not None:
            review_revision = task["result_revision"]
        elif not job.get("team") and job["kind"] in {"review", "help"}:
            pending = next((event for event in reversed(self.store.snapshot(job["room_id"])["events"])
                            if event["kind"] == "message" and event.get("job_id") == job["parent_id"]), None)
            if pending:
                review_revision = pending.get("artifact_revision", review_revision)
        inspected = current if review_revision == current["revision"] else project.metadata_snapshot(revision=review_revision)
        job["artifact_base_revision"] = current["revision"]
        job["artifact_inspected_revision"] = review_revision
        binding = job.get("team") or {}
        observations = self.store.inspection_context(job["room_id"], job["provider"],
            binding.get("run_id"), binding.get("task_id"), binding.get("job_phase", job["kind"]))
        context = prompt_context(project, current=current, inspected=inspected, observations=observations)
        if job["mode"] == "native_project":
            context["project"]["source"] = dict(inspected.get("source") or {})
        return context

    def _hold_tree(self, key, cancelled=None, *, wait=True):
        """Take (room, session)'s private tree for a preparation or the host's upkeep; False when busy and not waiting."""
        with self._tree_turn:
            while key in self._tree_holds:
                if not wait:
                    return False
                if cancelled is not None and cancelled():
                    raise native_workspace.NativeWorkspaceError("native_preparation_cancelled")
                self._tree_turn.wait(0.2)
            self._tree_holds.add(key)
            return True

    def _release_tree(self, key):
        with self._tree_turn:
            self._tree_holds.discard(key)
            self._tree_turn.notify_all()

    def _prepare_native_workspace_held(self, job, cancelled):
        key = (job["room_id"], job["provider"])
        self._hold_tree(key, cancelled)
        try:
            return self._prepare_native_workspace(job, cancelled)
        finally:
            self._release_tree(key)

    def _start_tree_upkeep(self):
        """Set aside private trees and exports nothing refers to, then tidy on a thread.

        Runs as the service starts, before any call is prepared, so no tree being
        built can be taken for a leftover. The thread deletes what was set aside
        and lets trees an older version copied byte by byte share storage. None
        of it may keep the service from starting.
        """
        try:
            rooms = self.store.native_rooms()
            self._set_aside_unreferenced(rooms)
            runtime = self.workspace.parent
            for room_id, name in private_trees.leftover_exports(runtime, rooms):
                private_trees.move_to_trash(runtime, private_trees.EXPORTS, room_id, name)
        except Exception:
            rooms = {}
        upkeep = threading.Thread(target=self._tree_upkeep, args=(sorted(rooms),), name="private-tree-upkeep", daemon=True)
        upkeep.start()
        return upkeep

    def _set_aside_unreferenced(self, rooms):
        """Move the private trees of these rooms that no stored state names into the trash.

        Only while nothing is building a tree for these rooms: the service is
        starting, or the room is stopped. The folders partners' CLIs ran in are
        recorded first, so deleting the room later still finds their sessions.
        A room left with no tree at all has its baseline packs go too: no tree
        needs them (each holds its own clones), and a new tree makes them again.
        """
        runtime = self.workspace.parent
        referenced = self.store.private_tree_references()
        found = [entry for entry in private_trees.entries(runtime, rooms) if entry not in referenced]
        projects = {}
        for bucket, room_id, name in found:
            projects.setdefault(room_id, []).extend(private_trees.project_paths(runtime, bucket, room_id, name))
        for room_id, paths in projects.items():
            if paths:
                self.store.record_private_trees_released(room_id, paths)
        moved = []
        for bucket, room_id, name in found:
            if private_trees.move_to_trash(runtime, bucket, room_id, name):
                moved.append((bucket, room_id, name))
        for room_id in private_trees.idle_packs(runtime, rooms):
            if private_trees.move_to_trash(runtime, baseline_packs.ROOT, room_id):
                moved.append((baseline_packs.ROOT, room_id, None))
        return moved

    def _tree_upkeep(self, rooms):
        try:
            private_trees.empty_trash(self.workspace.parent, lambda: self._closed)
            for room_id in rooms:
                if self._closed:
                    return
                self._share_room_trees(room_id)
        except Exception:
            pass  # Upkeep only saves space; the next start tries again.

    def _share_room_trees(self, room_id):
        """Let each idle private tree an older version copied byte by byte share storage. Off the loop."""
        try:
            project = self._project(room_id)
            rows = self.store.native_workspace_rows(room_id)
        except (RoomError, ProjectWorkspaceError):
            return
        for provider, raw in rows:
            if self._closed:
                return
            try:
                if native_workspace.storage_shared(json.loads(raw)["project"]):
                    continue
            except (KeyError, TypeError, ValueError):
                continue
            key = (room_id, provider)
            if not self._hold_tree(key, wait=False):
                continue  # Its preparation shares it.
            try:
                # Under the hold no preparation can start; a call already running keeps its tree as it is.
                state = self.store.native_workspace(room_id, provider)
                if state is None or not self.store.session_idle(room_id, provider):
                    continue
                with project.stored_versions() as stored:
                    native_workspace.share_unchanged(state["project"], state, stored, lambda: self._closed)
            except (native_workspace.NativeWorkspaceError, ProjectWorkspaceError, RoomError, OSError,
                    KeyError, TypeError, ValueError):
                continue
            finally:
                self._release_tree(key)

    def _baseline_packs(self, room_id):
        """Where this room's private trees leave and find their baseline packs (see baseline_packs)."""
        return self.workspace.parent / baseline_packs.ROOT / room_id

    def _prepare_native_workspace(self, job, cancelled):
        project = self._project(job["room_id"])
        exported_root = self.workspace.parent / "native-exports" / job["room_id"]
        exported_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        export = exported_root / job["id"]
        state = self.store.native_workspace(job["room_id"], job["provider"])
        directed_retained = self.store.directed_retained_work(job["room_id"], job["provider"])
        try:
            incoming = project.materialize_snapshot(export, job["artifact_inspected_revision"], cancelled=cancelled)
            destination = self.workspace.parent / "native-workspaces" / job["room_id"]
            destination.mkdir(mode=0o700, parents=True, exist_ok=True)
            # A withdrawn task's unsubmitted bytes go before this call can see or submit them.
            discarded = self._discard_withdrawn_private(job["room_id"], job["provider"],
                                                        None if state is None or state.get("partial_archive") else state)
            if discarded is not None:
                state = discarded
            released = self._release_carried_private(job["room_id"], job["provider"],
                                                     None if state is None or state.get("partial_archive") else state)
            if released is not None:
                state = released
            if state is None or state.get("partial_archive"):
                handoff = self.store.snapshot(job["room_id"]).get("native_handoff")
                kwargs = {}
                if handoff and state is None and not self.store.member_invited(job["room_id"], job["provider"]):
                    retained = self.store.handoff_exports(job["room_id"])
                    if retained is not None and retained.get("binding") != handoff:
                        raise RoomError("purge_dependency_unconfirmed")
                    old = None if retained else self._project(handoff["source_room_id"])
                    roots = self.workspace.parent / "native-handoffs" / job["room_id"]
                    roots.mkdir(mode=0o700, parents=True, exist_ok=True)
                    for label, revision in (("baseline", 1), ("previous", handoff["revision"])):
                        if retained:
                            path = Path(retained[label]["directory"])
                            expected_root = self.workspace.parent / "native-handoffs" / job["room_id"]
                            if not path.is_relative_to(expected_root) or any(part.is_symlink() for part in (path, *path.parents)):
                                raise RoomError("purge_dependency_unconfirmed")
                            metadata = retained[label]["manifest"]
                        else:
                            path = roots / (label + "-" + job["provider"])
                            metadata = old.materialize_snapshot(path, revision, cancelled=cancelled)
                        if label == "baseline":
                            kwargs["baseline_directory"] = str(path)
                            kwargs["baseline_manifest"] = metadata
                        else:
                            kwargs["candidate_directory"] = str(path)
                            kwargs["candidate_manifest"] = metadata
                name = job["provider"] if state is None else job["provider"] + "-" + str(uuid4())
                state = native_workspace.prepare_workspace(destination / name, export, incoming, cancelled=cancelled,
                                                             baseline_packs=self._baseline_packs(job["room_id"]), **kwargs)
            else:
                # Unpublished work that meets a newer shared version is merged as git
                # merges, except files the host holds frozen for an audit of exact bytes.
                # A held-back task's kept edits merge too, while they are still exactly
                # what the host recorded: the host then records what it wrote. Its
                # partner may have to review a result on those files, and kept frozen
                # they would read as neither that result nor a recorded state.
                held = [item for item in self.store.held_retained_work(job["room_id"], job["provider"], job["team"]["task_id"])
                        if all(self._private_digest(state, path) == file["sha256"] for path, file in item["files"].items())]
                frozen = set(self.store.partner_retained_files(job["room_id"], job["provider"])) - {
                    path for item in held for path in item["files"]}
                if directed_retained:
                    frozen.update(file["path"] for file in directed_retained["observation"]["files"])
                if job["team"]["job_phase"] == "plan":
                    earlier = self.store.native_preexisting_work_candidate(job["room_id"], job["id"])
                    frozen.update(earlier["write_paths"] if earlier else [])
                state = native_workspace.sync_workspace(state["project"], state, export, incoming, cancelled=cancelled,
                                                        merge=True, frozen=frozen)
                self._record_held_merges(job, state, held)
                if not native_workspace.storage_shared(state["project"]):
                    # An older version copied the project byte by byte into this tree: from
                    # now on its unchanged files share the stored versions' storage.
                    with project.stored_versions() as stored:
                        native_workspace.share_unchanged(state["project"], state, stored, cancelled)
            state.update(revision=incoming["revision"], index_sha256=incoming["index_sha256"], blocked=[])
            self._carry_departed_files(job, state, cancelled)
            if directed_retained and state["project"] == directed_retained["source_project"]:
                paths = [file["path"] for file in directed_retained["observation"]["files"]]
                changes = native_workspace.collect_changes(state["project"], state, paths, resolved_conflicts=[])
                observed = self._native_metadata_observation(state, changes, paths, [])
                if changes["blocked"] or {file["path"]: file["sha256"] for file in observed["files"]} != {
                        file["path"]: file["sha256"] for file in directed_retained["observation"]["files"]}:
                    raise RoomError("native_recovery_unpublished_changes")
                job["native_preexisting_work"] = directed_retained
            if job["team"]["job_phase"] == "plan":
                retained = self.store.native_preexisting_work_candidate(job["room_id"], job["id"])
                if retained is not None:
                    changes = native_workspace.collect_changes(state["project"], state, retained["write_paths"], resolved_conflicts=[])
                    if changes["blocked"]:
                        raise RoomError("native_recovery_unpublished_changes")
                    snapshot = self.store.snapshot(job["room_id"])
                    observation = self._audit_native_metadata_candidate(snapshot, retained, state, changes)
                    self.store.record_native_preexisting_work(job["id"], retained, observation)
                    job["native_preexisting_work"] = {"candidate": retained, "observation": observation}
            partner_inspection = job.get("partner_handoff_inspection")
            submission = self._native_submission_correction(job)
            correction = ((partner_inspection or {}).get("observation") or submission or job.get("native_partial_inspection")
                          or job.get("native_readonly_discussion")
                          or self._native_partial_resume(job))
            if correction is not None:
                task = next((item for item in self.store.snapshot(job["room_id"])["team"]["tasks"]
                            if item["id"] == job["team"]["task_id"]), None)
                paths = (partner_inspection["paths"] if partner_inspection else
                         [file["path"] for file in submission["files"]] if submission is not None else
                         task["write_paths"] if task else [])
                changes = self._audited_native_changes(job, state, paths, correction.get("resolved_conflicts", []))
                observed = self._native_metadata_observation(state, changes, paths, [])
                if self._unexpected_outside(changes, correction, state) or observed["files"] != correction["files"]:
                    raise RoomError("native_recovery_unpublished_changes")
            self.store.save_native_workspace(job["room_id"], job["provider"], state)
            return state
        finally:
            if export.exists():
                import shutil
                shutil.rmtree(export)

    def _record_held_merges(self, job, state, held):
        """Record what a held-back task's kept files hold after this call's start synced them.

        Each changed file keeps the task's edit: merged with the newer shared
        version, or, where both changed the same lines, between git's markers with
        the kept bytes under the conflict's yours_path; that conflict goes back
        with the task. The record is what the host audits those files against
        until the task works again (_audited_native_changes)."""
        manifest = {entry["path"]: entry["sha256"] for entry in state["files"]}
        conflicts = {item["path"] for item in state.get("conflicts", [])}
        changed = []
        for item in held:
            files = [{"path": path, "previous_sha256": manifest.get(path), "sha256": self._private_digest(state, path)}
                     for path in sorted(item["files"])]
            if all((file["previous_sha256"], file["sha256"]) == (item["files"][file["path"]].get("previous_sha256"),
                                                                item["files"][file["path"]]["sha256"]) for file in files):
                continue
            changed.append({**{key: item[key] for key in ("task_id", "run_id", "assignment_epoch", "result_version", "source_job_id")},
                            "files": files, "conflict_paths": sorted(path for path in item["files"] if path in conflicts)})
        if changed:
            self.store.record_held_work_merged(job["id"], changed)

    async def _native_workspace_for_job(self, job):
        stop = threading.Event()
        task = asyncio.create_task(asyncio.to_thread(self._prepare_native_workspace_held, job, stop.is_set))
        try:
            await asyncio.wait({task})
            return task.result()
        except asyncio.CancelledError:
            stop.set()
            # Peer halt and service shutdown can cancel the same worker twice.
            # Keep ownership of the thread until it observes stop; a second
            # cancellation must not orphan its eventual preparation exception.
            while not task.done():
                try:
                    await asyncio.wait({task})
                except asyncio.CancelledError:
                    continue
            try:
                task.result()
            except Exception:
                pass
            raise

    @staticmethod
    def _native_permission(job):
        return native_permission(job.get("work_mode"), job.get("runtime_settings"),
                                 inspection=bool(job.get("native_partial_inspection") or job.get("partner_handoff_inspection")))

    def _uses_stable_native_schema(self, job):
        from .room_response_schema import stable_native_schema
        spec = self.registry.get(job["provider"])
        return job.get("mode") == "native_project" and spec is not None and stable_native_schema(spec.adapter)

    def _native_submission_correction(self, job):
        return next(({**event["observation"], "purpose": event.get("purpose", "metadata_only")}
                     for event in reversed(self.store.snapshot(job["room_id"])["events"])
                     if event["kind"] == "native_submission_correction" and event.get("job_id") == job["id"]), None)

    def _native_partial_resume(self, job):
        return next((event["observation"] for event in reversed(self.store.snapshot(job["room_id"])["events"])
                     if event["kind"] == "native_partial_work_queued" and event.get("job_id") == job["id"]), None)

    @staticmethod
    def _native_metadata_observation(state, collected, allowed, missing, resolved=()):
        previous = {entry["path"]: entry["sha256"] for entry in state["files"]}
        changed = {entry["path"]: entry["sha256"] for entry in collected["files"]}
        return {"files": [{"path": path, "previous_sha256": previous.get(path),
                           "sha256": changed.get(path, previous.get(path))} for path in sorted(allowed)],
                "changed_paths": sorted(changed), "missing_reason_paths": sorted(missing),
                "resolved_conflicts": sorted(resolved),
                **({"unpublished_generated": collected["generated"]} if collected.get("generated") else {})}

    @staticmethod
    def _extension_paths(job, parsed):
        """Well-formed paths this work call's own extend adds to its task.

        They count as the task's paths for this very submission, so the files
        changed there are collected and imported like any owned path. Whether
        the extension is allowed is still decided by team validation, which
        refuses the whole reply before anything is imported.
        """
        team = job.get("team") or {}
        if (team.get("job_phase") != "work" or not isinstance(parsed, dict)
                or read_only(job.get("work_mode"), job.get("runtime_settings"))):
            return []
        limit = 1024 if job.get("mode") in {"project_folder", "native_project"} else 240
        paths = []
        for command in parsed.get("commands") or []:
            if (isinstance(command, dict) and command.get("type") == "extend" and command.get("task_id") == team.get("task_id")
                    and isinstance(command.get("write_paths"), list)):
                for path in command["write_paths"]:
                    try:
                        _task_paths([path], max_length=limit)
                    except RoomError:
                        continue
                    paths.append(path)
        return list(dict.fromkeys(paths))

    @staticmethod
    def _free_changed_paths(job, task, collected):
        """Changed files outside this call's paths. Another task listing one takes
        nothing from this call: write_paths only show the board who is changing what."""
        return [item["path"] for item in collected["blocked"] if item["reason"] == "native_path_not_owned"]

    def _merge_newer_shared(self, job, state, collected):
        """Merge into this call's changed files what other results published since its tree was synced.

        Returns (state, merged paths, conflict paths, whether anything was
        merged at all); see native_workspace.merge_shared. Only files this call
        changed are looked at; the rest of its tree takes the newer shared bytes
        at its next sync. Sets the revision this result is then imported on: the
        newest one whenever the shared copy moved on, even when none of this
        call's files did, as long as no version in between held other bytes
        for any of them. Each file still lands only on the exact bytes it
        started from, so landing on the newest version overwrites nothing; it
        only stops the publish refusing a file whose bytes nobody changed
        because another result touched it otherwise (its executable bit, its
        owner when the same bytes were published again). A file changed and
        changed back in between is still refused at the publish, as before.
        """
        project = self._project(job["room_id"])
        revision = project.metadata_snapshot()["revision"]
        if revision == state["revision"] or not collected["files"]:
            return state, [], [], False
        paths = [file["path"] for file in collected["files"]]
        current = {}
        for offset in range(0, len(paths), 16):
            current.update({entry["path"]: entry for entry in project.metadata_for_paths(paths[offset:offset + 16])})
        moved = [file["path"] for file in collected["files"]
                 if (current[file["path"]]["sha256"] if file["path"] in current else None) != file["previous_sha256"]]
        if not moved:
            started = {file["path"]: file["previous_sha256"] for file in collected["files"]}
            for number in range(state["revision"] + 1, revision):
                between = {}
                for offset in range(0, len(paths), 16):
                    between.update({entry["path"]: entry["sha256"] for entry in
                                    project.metadata_for_paths(paths[offset:offset + 16], revision=number)})
                if any(between.get(path) != sha for path, sha in started.items()):
                    return state, [], [], False
            job["native_apply_revision"] = revision
            return state, [], [], False
        job["native_apply_revision"] = revision
        present = [path for path in moved if path in current]
        raw = {}
        for offset in range(0, len(present), 16):
            raw.update(project.raw_files_for_paths(present[offset:offset + 16], revision=revision))
        shared = {path: {**current[path], "raw": raw[path]} if path in current else None for path in moved}
        state, merged, conflicted = native_workspace.merge_shared(state["project"], state, shared)
        self.store.save_native_workspace(job["room_id"], job["provider"], state)
        self.store.record_native_merge(job["id"], revision=revision, merged=merged, conflicts=conflicted)
        return state, merged, conflicted, True

    def _extend_to_reply_files(self, job, parsed):
        """Files a work reply sends outside its task join the task, as its own extend
        would add them: write_paths only show the board what a task changes, as in a
        native room (_grant_free_paths). Team validation still decides the extend."""
        if job["team"]["job_phase"] != "work" or not parsed.get("files"):
            return
        task = next((item for item in self.store.snapshot(job["room_id"])["team"]["tasks"]
                     if item["id"] == job["team"]["task_id"]), None)
        if task is None:
            return
        allowed = _with_extension(task["write_paths"], self._extension_paths(job, parsed))
        free = [file["path"] for file in parsed["files"] if isinstance(file, dict)
                and isinstance(file.get("path"), str) and file["path"] not in allowed]
        self._grant_free_paths(job, parsed, task, allowed, list(dict.fromkeys(free)))

    @staticmethod
    def _shared_versions(project, paths, revision):
        """{path: (entry, exact bytes)} of the files among paths that exist at revision."""
        if isinstance(project, FolderWorkspace):
            entries = {}
            for offset in range(0, len(paths), 16):
                entries.update({entry["path"]: entry for entry in
                                project.metadata_for_paths(paths[offset:offset + 16], revision=revision)})
            present = [path for path in paths if path in entries]
            raw = {}
            for offset in range(0, len(present), 16):
                raw.update(project.raw_files_for_paths(present[offset:offset + 16], revision=revision))
            return {path: (entries[path], raw[path]) for path in present}
        wanted = set(paths)
        return {file["path"]: (file, file["content"].encode("utf-8"))
                for file in project.snapshot(revision=revision)["files"] if file["path"] in wanted}

    def _merge_newer_reply(self, job, parsed):
        """Merge into a work reply's files what other results published since the revision it was written on.

        A reply room's counterpart of _merge_newer_shared. Each file the shared
        copy changed since then is merged three ways, as git merges it, from that
        revision's bytes, the shared bytes and the reply's. When all merge, the
        reply's files carry the merged text, each on the shared bytes as its
        previous version, and land on the newer revision; who wrote a file last
        does not refuse it (TeamStore.make_grant). When one conflicts, nothing of
        the reply lands: its complete is dropped and the task goes back to its
        partner with each conflicting file between git's markers (TeamStore.finish,
        merge_conflicts). A file whose stated previous version is not the one at
        that revision is left as it is; the commit refuses it as before.
        """
        project = self._project(job["room_id"])
        base = parsed["base_revision"]
        head = (project.metadata_snapshot() if isinstance(project, FolderWorkspace) else project.snapshot())["revision"]
        if head == base:
            return
        files = [file for file in parsed["files"] if isinstance(file, dict) and isinstance(file.get("path"), str)]
        current = self._shared_versions(project, [file["path"] for file in files], head)
        moved = [file for file in files if (current[file["path"]][0]["sha256"] if file["path"] in current else None)
                 != file.get("previous_sha256")]
        if not moved:
            return
        before = self._shared_versions(project, [file["path"] for file in moved], base)
        if any((before[file["path"]][0]["sha256"] if file["path"] in before else None) != file.get("previous_sha256")
               for file in moved):
            return
        results = []
        for file in moved:
            path = file["path"]
            ours = file["content"].encode("utf-8") if isinstance(file.get("content"), str) else None
            try:
                text, clean = native_workspace.merge_text(before[path][1] if path in before else None, ours,
                                                          current[path][1] if path in current else None,
                                                          labels=("your reply", "base both started from", "shared copy (landed first)"))
            except (OSError, subprocess.SubprocessError):
                return  # git cannot run here: the commit refuses the file as before
            results.append((file, text, clean))
        conflicts = [(file["path"], text) for file, text, clean in results if not clean]
        self.store.record_native_merge(job["id"], revision=head, merged=[] if conflicts else [file["path"] for file in moved],
                                       conflicts=[path for path, _ in conflicts])
        if conflicts:
            job["native_merge_conflicts"] = [{"path": path, "sha256": hashlib.sha256(text).hexdigest() if text is not None else None,
                                              **({"text": text.decode("utf-8")} if text is not None else {})}
                                             for path, text in conflicts]
            parsed["commands"] = [command for command in parsed["commands"] if command["type"] != "complete"]
            parsed["files"] = []
            return
        grants = {}
        for file, text, _ in results:
            entry = current[file["path"]][0]
            file.update(content=text.decode("utf-8"), previous_sha256=entry["sha256"])
            if entry.get("owner") not in {None, job["provider"]}:
                grants[file["path"]] = {"old_owner": entry["owner"], "new_owner": job["provider"], "sha256": entry["sha256"]}
        job["reply_apply_revision"] = head
        job["reply_merge_grants"] = grants

    @staticmethod
    def _private_digest(state, name):
        try:
            path = Path(state["project"]) / name
            return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() and not path.is_symlink() else None
        except OSError:
            return None

    def _native_leftover(self, state):
        """Every file already changed in a private tree as a call begins, with its bytes' digest."""
        try:
            changes = native_workspace.collect_changes(state["project"], state, [], resolved_conflicts=[])
        except (native_workspace.NativeWorkspaceError, OSError, ValueError):
            return {}
        return {item["path"]: self._private_digest(state, item["path"]) for item in changes["blocked"]
                if item["reason"] == "native_path_not_owned"}

    def _unchanged_leftover(self, job, state):
        """The files already changed as this call began that still hold the same bytes."""
        return {name for name, digest in (job.get("native_leftover") or {}).items()
                if self._private_digest(state, name) == digest}

    async def _tidy_private_changes(self, room_id, provider):
        """Give a partner that has just become free a task to sort out what its private copy holds outside every task.

        Files a call wrote outside its task stay in its partner's private copy
        when the call never reports: a stop cut it off, or its outcome could
        not be confirmed. Every later call of that partner finds them already
        there and leaves them alone (_unchanged_leftover), so nothing ever
        published or removed them; one real room piled up hundreds over many
        restarts, and its page asked the user to settle them one by one. The
        partner who wrote them decides instead, in a task of its own
        (TeamStore.schedule_private_tidy). Its private tree is read off the
        loop, once per change of what the read depends on (private_tree_key).
        With nothing of its own to sort out, it may take in what an identity
        that cannot be called in this round left (_tidy_departed_changes).
        Returns whether a task was handed out to it.
        """
        try:
            if not self.store.private_tidy_due(room_id, provider):
                return False
            scanned = await self._stranded_scan(room_id, provider, provider)
            if scanned is None:
                return False
            if not scanned:
                return await self._tidy_departed_changes(room_id, provider)
            if not self.store.private_tidy_due(room_id, provider, scanned):
                return False
            return self.store.schedule_private_tidy(room_id, provider, scanned) is not None
        except RoomError:
            return False  # The room moved meanwhile; its next free moment looks again.

    @contextlib.contextmanager
    def _reading_tree(self, room_id, reader):
        # Only reading: a service that stops now still leaves the room's calls running.
        self._tree_readers[(room_id, reader)] = self._tree_readers.get((room_id, reader), 0) + 1
        try:
            yield
        finally:
            self._tree_readers[(room_id, reader)] -= 1
            if not self._tree_readers[(room_id, reader)]:
                del self._tree_readers[(room_id, reader)]

    async def _stranded_scan(self, room_id, provider, reader):
        """What _stranded_private_changes finds in this identity's tree, read again only when what
        it depends on changed; None when it has no tree. reader is the worker that reads it."""
        key = self.store.private_tree_key(room_id, provider)
        if key is None:
            return None
        scanned = self._stranded_scans.get((room_id, provider))
        if scanned is None or scanned[0] != key:
            with self._reading_tree(room_id, reader):
                scanned = (key, await asyncio.to_thread(self._stranded_private_changes, room_id, provider))
            if len(self._stranded_scans) > 2000:
                self._stranded_scans.clear()
            self._stranded_scans[(room_id, provider)] = scanned
        return scanned[1]

    async def _tidy_departed_changes(self, room_id, receiver):
        """Give this free session a task to sort out what an identity that cannot be called in this round left.

        Out of quota, refused by its account, or a parallel session its partner may
        no longer run: such an identity is never handed a tidy task of its own
        (TeamStore.private_tidy_due), and what its cut-off calls left in its copy
        would wait there for nobody. A session that may be called takes them instead
        (TeamStore.departed_tidy_sources), as a tidy task of its own whose call
        begins with them in its own copy (_carry_departed_files); what it keeps is
        published with that result and reviewed. Only files its copy can take in
        as they are (_departed_private_changes); both trees are read off the loop,
        as this worker's reading. Returns whether a task was handed out to it.
        """
        for source in self.store.departed_tidy_sources(room_id, receiver):
            files = await self._departed_scan(room_id, source, receiver)
            if files and self.store.schedule_private_tidy(room_id, receiver, [file["path"] for file in files],
                                                          source=source, files=files) is not None:
                return True
        return False

    async def _departed_scan(self, room_id, source, receiver):
        """_departed_private_changes, read again only when either tree's key changed."""
        key = (self.store.private_tree_key(room_id, source), self.store.private_tree_key(room_id, receiver))
        if None in key:
            return []
        scanned = self._departed_scans.get((room_id, receiver, source))
        if scanned is None or scanned[0] != key:
            stranded = await self._stranded_scan(room_id, source, receiver)
            files = []
            if stranded:
                with self._reading_tree(room_id, receiver):
                    files = await asyncio.to_thread(self._departed_private_changes, room_id, source, receiver, stranded)
            if len(self._departed_scans) > 2000:
                self._departed_scans.clear()
            scanned = self._departed_scans[(room_id, receiver, source)] = (key, files)
        return scanned[1]

    def _departed_look(self, room_id, receiver):
        """For the end of a round, without reading a tree: (whether what a departed identity
        left is still to be read for this session, whether a task was handed to it from
        what was read already)."""
        for source in self.store.departed_tidy_sources(room_id, receiver):
            key = (self.store.private_tree_key(room_id, source), self.store.private_tree_key(room_id, receiver))
            if None in key:
                continue
            scanned = self._departed_scans.get((room_id, receiver, source))
            if scanned is None or scanned[0] != key:
                return True, False
            if scanned[1] and self.store.schedule_private_tidy(room_id, receiver, [file["path"] for file in scanned[1]],
                                                               source=source, files=scanned[1]) is not None:
                return False, True
        return False, False

    def _departed_private_changes(self, room_id, source, receiver, stranded):
        """Of the files source's copy holds outside every task (stranded), those receiver's copy
        can take in as they are: [{path, previous_sha256, sha256}], sha256 what source holds.

        Both copies must have started the file from the same published version and the
        receiver's must still hold it unchanged: a file the shared copy changed since
        source last saw it would bring an older version back over a newer one, and one
        the receiver holds for a task of its own belongs to that task. Those stay where
        they are (source sorts them out itself, should it be called again). So does
        anything under a task taken from source in this round (TeamStore.taken_task_paths):
        that is a failed call's half-done edit to work another session now redoes, not a stray."""
        try:
            theirs, ours = self.store.native_workspace(room_id, source), self.store.native_workspace(room_id, receiver)
            if theirs is None or ours is None or theirs.get("partial_archive") or ours.get("partial_archive"):
                return []
            before = {entry["path"]: entry["sha256"] for entry in theirs["files"]}
            base = {entry["path"]: entry["sha256"] for entry in ours["files"]}
            named = {path.casefold(): path for path in base}
            unsettled = {item["path"].casefold() for state in (theirs, ours) for item in state.get("conflicts", [])}
            kept = self._kept_for_tasks(room_id, receiver)
            taken = {path.casefold().rstrip("/") for path in self.store.taken_task_paths(room_id, source)}
            files = []
            for path in stranded:
                folded = path.casefold()
                if (folded in kept or folded in unsettled or named.get(folded, path) != path
                        or before.get(path) != base.get(path)
                        or any(folded == root or folded.startswith(root + "/") for root in taken)):
                    continue
                sha = self._private_digest(theirs, path)
                if sha != before.get(path):
                    files.append({"path": path, "previous_sha256": before.get(path), "sha256": sha})
            return files
        except (RoomError, OSError, KeyError, TypeError):
            return []

    # The key of the one task per room that looks at its private trees before a round is assessed.
    _TIDY_SWEEP = "#private-tidy"

    def _tidy_before_checkpoint(self, room_id):
        """Whether the end of this round waits for the partners' private trees to be looked at.

        Every task is delivered and nothing runs. A partner whose last free
        moment came after that was never looked at during the round, and the
        wrap-up would assess a goal whose files are still stuck in its copy.
        Each identity's tree is read (off the loop, in a task the room's
        settling waits for) unless it was read for the board as it stands; a
        partner with files to sort out gets its task now and the round goes on.
        So does one with nothing of its own while an identity that cannot be
        called left files it may take in (_tidy_departed_changes).
        """
        sweep = self._workers.get((room_id, self._TIDY_SWEEP))
        if sweep is not None and not sweep.done() and sweep is not asyncio.current_task():
            return True  # Its wake, once it has looked, decides.
        stale, scheduled = [], False
        for provider in self.store.member_ids(room_id):
            if not self.store.private_tidy_due(room_id, provider):
                continue
            key = self.store.private_tree_key(room_id, provider)
            if key is None:
                continue  # No private tree of its own to look at (_tidy_private_changes never scans it).
            scanned = self._stranded_scans.get((room_id, provider))
            if scanned is None or scanned[0] != key:
                stale.append(provider)
            elif scanned[1]:
                if self.store.schedule_private_tidy(room_id, provider, scanned[1]) is not None:
                    scheduled = True
            else:
                unread, handed = self._departed_look(room_id, provider)
                if unread:
                    stale.append(provider)
                scheduled = scheduled or handed
        if stale:
            task = asyncio.create_task(self._tidy_sweep(room_id, stale))
            self._workers[(room_id, self._TIDY_SWEEP)] = task
            task.add_done_callback(self._worker_done)
        return scheduled or bool(stale)

    async def _tidy_sweep(self, room_id, providers):
        for provider in providers:
            if await self._tidy_private_changes(room_id, provider):
                continue
            # Not read (no longer due, or the read failed): not tried again for the
            # board as it stands, or every wake would start another sweep.
            try:
                key = self.store.private_tree_key(room_id, provider)
            except RoomError:
                continue
            if key is not None and (self._stranded_scans.get((room_id, provider)) or (None,))[0] != key:
                self._stranded_scans[(room_id, provider)] = (key, [])
            try:
                for source in self.store.departed_tidy_sources(room_id, provider):
                    looked = (self.store.private_tree_key(room_id, source), key)
                    if None not in looked and (self._departed_scans.get((room_id, provider, source)) or (None,))[0] != looked:
                        self._departed_scans[(room_id, provider, source)] = (looked, [])
            except RoomError:
                continue
        if not self._closed:
            self._wake(room_id)

    def _stranded_private_changes(self, room_id, provider, excluding=None):
        """The files this identity's private tree holds changed outside every task:
        not in its unfinished tasks' paths (other than excluding's), not kept
        frozen for a task's audit, and not already a tidy task's. A tree that
        cannot be read, or holds an audited scene, has none to hand out."""
        state = self.store.native_workspace(room_id, provider)
        if state is None or state.get("partial_archive"):
            return []
        kept = self._kept_for_tasks(room_id, provider, excluding)
        try:
            changes = native_workspace.collect_changes(state["project"], state, [], resolved_conflicts=[])
        except (native_workspace.NativeWorkspaceError, OSError, ValueError):
            return []
        return sorted(item["path"] for item in changes["blocked"] if item["reason"] == "native_path_not_owned"
                      and item["path"].casefold() not in kept)

    def _kept_for_tasks(self, room_id, provider, excluding=None):
        """Casefolded paths in this identity's private tree that one of its unfinished tasks
        publishes, a held task's record keeps, or another tidy task already has (handed
        out from this copy, or carried out of it: TeamStore.private_tidy_held); none of
        them is a stray file."""
        kept = set(self.store.unfinished_task_paths(room_id, provider, excluding=excluding))
        kept.update(self.store.partner_retained_files(room_id, provider, excluding_task=excluding))
        directed = self.store.directed_retained_work(room_id, provider)
        if directed:
            kept.update(file["path"] for file in directed["observation"]["files"])
        return {path.casefold() for path in kept} | self.store.private_tidy_held(room_id, provider, excluding)

    # How much of a tidy task's file list goes into its call's prompt; the whole list is in a file.
    _TIDY_FOLDERS, _TIDY_NAMED = 12, 20

    def _private_tidy_brief(self, job, state):
        """What a tidy task's call is told about the files it is to sort out.

        Counts and folders, and a few names from each folder, never hundreds
        of paths: the complete list, one file per line with whether it is new,
        changed or deleted and where its published version is, goes to a file
        next to the private copy (like the versions of a merge conflict). Files
        the host brought in from a departed identity's copy (_carry_departed_files)
        are counted under left_by and marked with that session in the list."""
        # Its own paths are what an earlier call of this task kept: still its to decide.
        stranded = self._stranded_private_changes(job["room_id"], job["provider"], excluding=job["team"]["task_id"])
        carry = self.store.private_tidy_carry(job["room_id"], job["team"]["task_id"])
        carried = self.store.private_tidy_carried(job["room_id"], job["team"]["task_id"]) if carry else {}
        root = Path(state["project"])
        baseline = {entry["path"]: entry for entry in state["files"]}
        conflicts = {item["path"]: item for item in state.get("conflicts", [])}
        kinds, lines = {"new": 0, "changed": 0, "deleted": 0}, []
        for path in stranded:
            entry = baseline.get(path)
            kind = "new" if entry is None else "changed" if os.path.lexists(root / path) else "deleted"
            kinds[kind] += 1
            line = kind + "\t" + path
            if entry is not None:
                line += "\tpublished version: " + str(root.parent / "baseline-objects" / entry["sha256"])
            if conflicts.get(path, {}).get("incoming_path"):
                line += "\tnewer shared version: " + conflicts[path]["incoming_path"]
            if path in carried:
                line += "\tleft by: " + carry["source"]
            lines.append(line)
        handoff = root.parent / "handoff"
        handoff.mkdir(mode=0o700, exist_ok=True)
        listing = handoff / ("private-tidy-" + job["team"]["task_id"] + ".txt")
        temporary = listing.with_name("." + listing.name + "-" + str(uuid4()))
        try:
            with temporary.open("x", encoding="utf-8") as output:
                output.write("".join(line + "\n" for line in lines))
            temporary.chmod(0o600)
            os.replace(temporary, listing)
        finally:
            temporary.unlink(missing_ok=True)
        # The deepest folder level that still fits the limit, so the folders say where the files are.
        depth, folders = 1, {}
        while True:
            grouped = {}
            for path in stranded:
                parts = path.split("/")[:-1]
                grouped.setdefault("/".join(parts[:depth]) or ".", []).append(path)
            if len(grouped) > self._TIDY_FOLDERS and folders:
                break
            folders = grouped
            if depth >= max((path.count("/") for path in stranded), default=0) or len(grouped) > self._TIDY_FOLDERS:
                break
            depth += 1
        ordered = sorted(folders.items(), key=lambda item: (-len(item[1]), item[0]))
        named, row = [], 0
        while len(named) < min(self._TIDY_NAMED, len(stranded)):
            for _, paths in ordered:
                if row < len(paths) and len(named) < self._TIDY_NAMED:
                    named.append(paths[row])
            row += 1
        shown = ordered[:self._TIDY_FOLDERS]
        return {"count": len(stranded), **kinds, "list_file": str(listing),
                "folders": [{"folder": folder, "files": len(paths)} for folder, paths in shown],
                **({"other_folders": len(ordered) - len(shown),
                    "files_in_other_folders": sum(len(paths) for _, paths in ordered[len(shown):])}
                   if len(ordered) > len(shown) else {}),
                "some_files": sorted(named),
                **({"left_by": {"session": carry["source"], "partner": partner_of(carry["source"]),
                                "files": sum(path in carried for path in stranded)}} if carry else {})}

    @staticmethod
    def _tolerated_free_paths(job, free, leftover):
        """Changed files that stay in the private tree without failing the
        call. What was already changed when the call began (leftover) is never
        held against it, whoever's task names the file. Beyond that, a call
        that publishes nothing (a plan, a review, a checkpoint) is not failed
        for a file nobody holds; a work call's own new change is its task's
        (granted above), and a help call's goes to a task of its helper's own
        (_help_files)."""
        phase = job["team"]["job_phase"]
        if phase == "work" or phase == "help" and read_only(job.get("work_mode"), job.get("runtime_settings")):
            return leftover
        return set(free) | leftover

    def _help_files(self, job, free, leftover):
        """What this help call wrote in its helper's private copy, to be delivered.

        A partner asked to record clips, or to fix a file, answers by doing it.
        One real helper recorded what a task was missing: its 208 files, all in
        that task's own folder, failed the call (native_changes_not_imported),
        stopped the room and cut off two others. They go to a tidy task of the
        helper instead, which the task that asked waits for
        (TeamStore._deliver_help_files). A corrected reply also answers for
        what its refused one wrote. A file one of the helper's own unfinished
        tasks lists is published with that task, as ever."""
        if job["team"]["job_phase"] != "help" or read_only(job.get("work_mode"), job.get("runtime_settings")):
            return []
        found = (self._native_submission_correction(job) or {}).get("found_outside_task") or {}
        written = sorted(path for path in free if path not in leftover or path in found)
        kept = self._kept_for_tasks(job["room_id"], job["provider"]) if written else set()
        return [path for path in written if path.casefold() not in kept]

    def _grant_free_paths(self, job, parsed, task, allowed, free):
        """A work call's free files join its task, as the call's own extend
        would add them. A native tool lets a model touch the file it needs."""
        if (task is None or job["team"]["job_phase"] != "work" or task.get("repair_execution_id")
                or read_only(job.get("work_mode"), job.get("runtime_settings"))):
            return []
        if not free:
            return []
        extend = next((command for command in parsed["commands"] if isinstance(command, dict)
                       and command.get("type") == "extend" and command.get("task_id") == task["id"]
                       and isinstance(command.get("write_paths"), list)), None)
        if extend is None:
            extend = {"type": "extend", "task_id": task["id"], "write_paths": []}
            parsed["commands"].insert(0, extend)
        extend["write_paths"] = _with_extension(extend["write_paths"], free)
        return free

    def _collect_native_changes(self, job, parsed):
        if parsed["files"] or parsed.get("edits"):
            raise RoomError("native_json_files_forbidden")
        # Native files come from this job's installed S/D tree. A model's
        # revision echo cannot replace that host binding or discard its edits.
        self._validate_native_workspace_binding(job)
        parsed["base_revision"] = job["artifact_base_revision"]
        task = next((task for task in self.store.snapshot(job["room_id"])["team"]["tasks"] if task["id"] == job["team"]["task_id"]), None)
        allowed = task["write_paths"] if task and job["team"]["job_phase"] == "work" and not read_only(job.get("work_mode"),job.get("runtime_settings")) else []
        if task:
            allowed = _with_extension(allowed, self._extension_paths(job, parsed))
        if set(parsed["resolved_conflicts"]) - set(allowed):
            raise RoomError("team_scope_conflict")
        state = self.store.native_workspace(job["room_id"], job["provider"])
        # What was already changed in this tree before the call began is not
        # this call's work: it is neither published with it nor held against it.
        leftover = self._unchanged_leftover(job, state)
        collected = self._audited_native_changes(job, state, allowed, parsed["resolved_conflicts"])
        free = self._free_changed_paths(job, task, collected) if collected["blocked"] else []
        grantable = [path for path in free if path not in leftover]
        if leftover and task is not None and self.store.is_private_tidy(job["room_id"], task["id"]):
            # A tidy task is about exactly the files its call found already changed: every one
            # still changed when it reports is kept, and published with it. Those its partner's
            # unfinished tasks list stay for those tasks.
            kept = self._kept_for_tasks(job["room_id"], job["provider"], excluding=task["id"])
            grantable = [path for path in free if path not in leftover or path.casefold() not in kept]
        granted = self._grant_free_paths(job, parsed, task, allowed, grantable)
        if granted:
            allowed = _with_extension(allowed, granted)
            collected = self._audited_native_changes(job, state, allowed, parsed["resolved_conflicts"])
            free = self._free_changed_paths(job, task, collected) if collected["blocked"] else []
        # Another result may have landed on the same files since this call began:
        # merge it in first, as git merges, so this result lands on top of it.
        state, merged, conflicted, rebased = self._merge_newer_shared(job, state, collected)
        if rebased:
            # Read the tree again even when nothing needed merging: a file whose
            # bytes the shared copy already holds is no change any more, and every
            # other moved file now starts from the shared version. Published with
            # the previous versions read before the merge, the whole result was
            # refused (project_file_conflict) and the room stopped. A resolution
            # stands only for a conflict that was open before this merge and still is.
            open_conflicts = {item["path"] for item in state.get("conflicts", [])}
            parsed["resolved_conflicts"] = [path for path in parsed["resolved_conflicts"]
                                            if path not in conflicted and path in open_conflicts]
            collected = self._audited_native_changes(job, state, allowed, parsed["resolved_conflicts"])
            free = self._free_changed_paths(job, task, collected) if collected["blocked"] else []
        state["blocked"] = collected["blocked"]
        state["generated"] = collected.get("generated", [])
        self.store.save_native_workspace(job["room_id"], job["provider"], state)
        if merged:
            job["native_merged_paths"] = merged
        unresolved = sorted(item["path"] for item in collected["blocked"] if item["reason"] == "native_unresolved_conflict")
        # What is left otherwise is a change this call may not publish at all:
        # a read-only room, an execution repair outside its paths.
        tolerated = self._tolerated_free_paths(job, free, leftover) | set(unresolved)
        if any(item["path"] not in tolerated for item in collected["blocked"]):
            raise RoomError("native_changes_not_imported")
        job["native_help_files"] = self._help_files(job, free, leftover)
        if unresolved:
            # A merge conflict is this task's to settle, like a git merge that
            # stopped on one: nothing of this result lands yet, its work stays
            # merged in the private tree, and its complete becomes the task's
            # next step (TeamStore.finish, merge_conflicts). Other commands stand.
            job["native_merge_conflicts"] = [{"path": path, "sha256": self._private_digest(state, path)} for path in unresolved]
            parsed["commands"] = [command for command in parsed["commands"] if command["type"] != "complete"]
            parsed["resolved_conflicts"] = []
            parsed["unchanged_paths"] = []
            parsed["files"] = []
            job["native_published_candidates"] = []
            return
        if job.get("native_apply_revision") is not None:
            # Merged onto a newer shared revision: this result lands on that one.
            parsed["base_revision"] = job["artifact_base_revision"] = job["artifact_inspected_revision"] = job["native_apply_revision"]
        correction = self._native_submission_correction(job)
        if correction is not None and correction.get("purpose", "metadata_only") != "response_format":
            observed = self._native_metadata_observation(state, collected, allowed, [])
            if observed["files"] != correction["files"]:
                raise RoomError("native_recovery_unpublished_changes")
        changed = {file["path"] for file in collected["files"]}
        if job["team"]["job_phase"] != "work":
            # Read-only references in planning/review are not write scopes or
            # proof that a file was read. Only the installed S/D audit above
            # decides whether this call changed anything publishable.
            parsed["unchanged_paths"] = []
        else:
            # A note that a file outside the task's scope was left alone (often
            # "I changed nothing" from a run-only task) is not a scope claim.
            # The audit above already keeps real unowned changes private, so
            # the note is dropped instead of stopping the room.
            parsed["unchanged_paths"] = [entry for entry in parsed["unchanged_paths"] if entry["path"] in set(allowed)]
        # Retained handoff files can be unchanged during this call while still
        # differing from the published baseline. The audited disk diff wins.
        parsed["unchanged_paths"] = [entry for entry in parsed["unchanged_paths"] if entry["path"] not in changed]
        parsed["files"] = [native_workspace.import_file(file) for file in collected["files"]]
        job["native_published_candidates"] = collected["files"]

    def _publish_refusal_handed_back(self, job, parsed, error):
        """A native work result the shared copy refused as stale goes back to its partner, as a merge conflict does.

        The merge before the publish takes in what others published
        (_merge_newer_shared), so this is a file whose shared bytes still are
        not the ones the result started from, for a reason the merge did not
        see. Nothing landed: the publish takes all of a result or none of it,
        and the private copy still holds every byte. The task goes back to its
        owner with the refused files named (TeamStore.finish, merge_conflicts);
        its next call starts with the private copy merged onto the newest shared
        version, as every native call does, and publishes from there. Its other
        commands stand, so files the call changed outside its task's list join
        the task and are not left behind in the private copy. Every other call
        goes on: stopping the room for it cut them all off, and the host then
        reran the whole board.

        A name that collides with the shared copy (another letter case, a file
        where it has a folder or the reverse) still stops the room: the owner's
        private copy cannot take the newer shared version over it, so a call
        handed the task back would fail before it starts.
        """
        if (error.code != "project_file_conflict" or error.collision or job.get("mode") != "native_project"
                or (job.get("team") or {}).get("job_phase") != "work"
                or read_only(job.get("work_mode"), job.get("runtime_settings"))):
            return False
        state = self.store.native_workspace(job["room_id"], job["provider"])
        paths = error.paths or [file["path"] for file in parsed["files"]]
        job["native_merge_conflicts"] = [{"path": path, "sha256": self._private_digest(state, path),
                                          "kind": "shared_copy_refused"} for path in paths]
        parsed["commands"] = [command for command in parsed["commands"] if command["type"] != "complete"]
        parsed["files"] = []
        parsed["resolved_conflicts"] = []
        parsed["unchanged_paths"] = []
        job["native_published_candidates"] = []
        return True

    def _validate_native_workspace_binding(self, job):
        binding = job.get("native_binding") or {}
        state = self.store.native_workspace(job["room_id"], job["provider"])
        revision = job.get("artifact_inspected_revision")
        project = self._project(job["room_id"])
        if (state is None or type(revision) is not int or type(binding.get("revision")) is not int
                or binding.get("revision") != revision or state["revision"] != revision
                or state["index_sha256"] != binding.get("index_sha256")
                or project.index_sha256(revision) != binding.get("index_sha256")
                or project_state(project, revision)[1] != binding.get("digest")
                or binding.get("task_id") != job["team"]["task_id"]
                or binding.get("result_version") != job["team"]["result_version"]):
            raise RoomError("native_recovery_binding_changed")

    def _quota_left_tree_unchanged(self, job):
        """A review or planning call never publishes files, so an unchanged
        private tree shows its quota stop left nothing behind to keep."""
        if (job.get("team") or {}).get("job_phase") not in {"plan", "coordinate", "review", "help"}:
            return False
        return self._tree_unchanged(job)

    def _failure_confined(self, job, result, code):
        """Did this failed call leave only what its own task may hold?

        Then, while other calls are running, the room need not stop for it:
        the store puts the task back and hands it out again. A review must
        have changed nothing. A work call may leave what its next call accounts
        for by the ordinary rules: unfinished edits in its own task's files,
        and new changes to any other file, which a successful call would have
        added to the task whichever task lists it. So may a help call, whose
        files its helper delivers in a task of its own (_help_files).
        What was already changed when the call began is not its doing.
        """
        if (not confinable_failure(job, result, code) or job.get("native_readonly_discussion")
                or job.get("native_partial_inspection") or job.get("partner_handoff_inspection")
                # Nobody else at work: skip the audit, the store keeps the usual stop anyway.
                or not any(room == job["room_id"] and provider != job["provider"] and not worker.done()
                           for (room, provider), worker in self._workers.items())):
            return False
        writes = job["team"]["job_phase"] == "work" and not read_only(job.get("work_mode"), job.get("runtime_settings"))
        task = next((item for item in self.store.snapshot(job["room_id"])["team"]["tasks"]
                     if item["id"] == job["team"]["task_id"]), None)
        if task is None or writes and task["owner"] != job["provider"]:
            return False
        try:
            state = self.store.native_workspace(job["room_id"], job["provider"])
            if state is None:
                return False
            collected = self._audited_native_changes(job, state, task["write_paths"] if writes else [], [])
        except (RoomError, ProjectWorkspaceError, native_workspace.NativeWorkspaceError, OSError, ValueError):
            return False
        accounted = self._unchanged_leftover(job, state)
        if writes or (job["team"]["job_phase"] == "help"
                      and not read_only(job.get("work_mode"), job.get("runtime_settings"))):
            accounted.update(self._free_changed_paths(job, task, collected))
        return all(item["path"] in accounted for item in collected["blocked"])

    def _rejection_contained(self, job, parsed):
        """Did a refused native reply leave its owner's private tree within its own task?

        Then refusing it touches nothing another task holds, and the board may
        hold back that task alone (TeamStore.finish). A review or help call
        must have changed nothing; a tree that cannot be read is not contained.
        What was already changed when the call began is not its doing."""
        if not job.get("team") or job.get("native_partial_inspection") or job.get("partner_handoff_inspection"):
            return False
        try:
            state = self.store.native_workspace(job["room_id"], job["provider"])
            task = next((item for item in self.store.snapshot(job["room_id"])["team"]["tasks"]
                         if item["id"] == job["team"]["task_id"]), None)
            if state is None or task is None:
                return False
            paths = (task["write_paths"] if job["team"]["job_phase"] == "work"
                     and not read_only(job.get("work_mode"), job.get("runtime_settings")) else [])
            paths = _with_extension(paths, self._extension_paths(job, parsed))
            leftover = self._unchanged_leftover(job, state)
            return all(item["path"] in leftover for item in self._audited_native_changes(job, state, paths, [])["blocked"])
        except (RoomError, ProjectWorkspaceError, native_workspace.NativeWorkspaceError, OSError, ValueError, KeyError, TypeError):
            return False

    @staticmethod
    def _model_service_error(result):
        """The partner's tool says the model service itself answered with an error.

        Only that typed diagnosis: not the partner's account, quota or context
        (each has its own path), and not a tool process that died for reasons
        nobody named, whose stop keeps the recoveries it already has."""
        observation = result.get("native_execution") if isinstance(result, dict) else None
        return (isinstance(observation, dict) and result.get("failure_code") in _PROVIDER_RETRY_FAILURES
                and (observation.get("failure_diagnostic") or {}).get("reason") == "provider_error")

    def _provider_error_resumable(self, job, result):
        """The model service ended this call with an error of its own; its session can go on."""
        observation = result.get("native_execution") if isinstance(result, dict) else None
        return (self._model_service_error(result) and observation.get("tool_calls") == observation.get("tool_results")
                and bool(job.get("team")) and resumable_after_outage(job["session_id"], result))

    def _failure_handoff(self, job, result, code):
        """Can this failed work call's task go whole to another partner, free right now?

        Only for a model-service error, when the call left nothing in its
        owner's private tree (so nothing private stays behind) and the board
        names someone who can take it."""
        if (not job.get("team") or job["team"]["job_phase"] != "work" or not self._model_service_error(result)
                or not confinable_failure(job, result, code)
                or job.get("native_readonly_discussion") or job.get("native_partial_inspection")
                or job.get("partner_handoff_inspection") or job.get("native_preexisting_work")
                or read_only(job.get("work_mode"), job.get("runtime_settings"))):
            return False
        return self.store.failure_handoff_recipient(job["id"]) is not None and self._tree_unchanged(job)

    def _tree_unchanged(self, job, own_paths=()):
        """No change in the provider's private tree beyond retained work and
        the failed task's own write paths."""
        if job.get("native_partial_inspection") or job.get("partner_handoff_inspection"):
            return False
        try:
            state = self.store.native_workspace(job["room_id"], job["provider"])
            return state is not None and not self._audited_native_changes(job, state, list(own_paths), [])["blocked"]
        except (RoomError, ProjectWorkspaceError, native_workspace.NativeWorkspaceError):
            return False

    def _audited_native_changes(self, job, state, allowed, resolved):
        # Other tasks' operation-audited D may share this provider's stable
        # tree. It remains frozen and private until that exact task works.
        held = self.store.partner_retained_files(job["room_id"], job["provider"], job["team"]["task_id"])
        if job.get("native_preexisting_work"):
            held.update({file["path"]: file for file in job["native_preexisting_work"]["observation"]["files"]})
        archive = state.get("partial_archive")
        if archive:
            archived = {file["path"]: file for file in archive["observation"]["files"]}
            if (set(archive["paths"]) != set(archived)
                    or any(path in held and held[path]["sha256"] != file["sha256"] for path, file in archived.items())):
                raise RoomError("native_recovery_unpublished_changes")
            held.update(archived)
        held = {path: file for path, file in held.items() if path not in allowed}
        changes = native_workspace.collect_changes(state["project"], state, sorted(set(allowed) | set(held)), resolved_conflicts=resolved)
        observed = self._native_metadata_observation(state, changes, list(held), [])
        # A kept file still in conflict with a newer shared version is never collected; its
        # bytes are what is kept, and the conflict is that task's, not this call's.
        conflicted = {item["path"] for item in changes["blocked"] if item["path"] in held}
        if any((self._private_digest(state, file["path"]) if file["path"] in conflicted else file["sha256"])
               != held[file["path"]]["sha256"] for file in observed["files"]):
            raise RoomError("native_recovery_unpublished_changes")
        return {**changes, "files": [file for file in changes["files"] if file["path"] in allowed],
                "blocked": [item for item in changes["blocked"] if item["path"] not in held],
                "retained_files": [{"path": path, "sha256": held[path]["sha256"]} for path in sorted(held)]}

    def _finish_partner_handoff_inspection(self, job, parsed, identity, usage, observation):
        expected = job["partner_handoff_inspection"]
        if (any(parsed.get(key) for key in ("commands", "files", "edits", "unchanged_paths", "resolved_conflicts"))
                or observation.get("permission") != "read_only" or observation.get("cleanup_confirmed") is not True
                or type(observation.get("tool_results")) is not int or observation["tool_results"] <= 0):
            raise RoomError("partner_handoff_binding_changed")
        self.store.validate_partner_inspection_identity(job["id"], identity)
        operation = next(item for item in self.store.partner_operations() if item["id"] == expected["operation_id"])
        target = next(item for item in operation["targets"] if item.get("inspection_job_id") == job["id"])
        self._check_partner_retained(operation, target)
        state = self.store.native_workspace(job["room_id"], job["provider"])
        changes = native_workspace.collect_changes(state["project"], state, expected["paths"], resolved_conflicts=[])
        if changes["blocked"] or self._native_metadata_observation(state, changes, expected["paths"], [])["files"] != expected["observation"]["files"]:
            raise RoomError("native_recovery_unpublished_changes")
        self.store.finish_job(job["id"], session_id=identity, message=parsed["message"], usage=usage, team_commands=[])
        self.store.finish_partner_inspection(job["id"], operation["id"], parsed["message"])

    def _finish_native_partial_inspection(self, job, parsed, identity, usage, observation):
        expected = job["native_partial_inspection"]
        commands = parsed["commands"]
        if (parsed["files"] or parsed["edits"] or parsed["resolved_conflicts"] or parsed["unchanged_paths"]
                or len(commands) != 1 or commands[0]["type"] not in {"complete", "block"}
                or commands[0]["task_id"] != job["team"]["task_id"]
                or parsed["base_revision"] != job["artifact_base_revision"]
                or observation.get("permission") != "read_only"
                or type(observation.get("tool_results")) is not int or observation["tool_results"] <= 0):
            raise RoomError("native_recovery_binding_changed")
        task = next(item for item in self.store.snapshot(job["room_id"])["team"]["tasks"]
                    if item["id"] == job["team"]["task_id"])
        state = self.store.native_workspace(job["room_id"], job["provider"])
        changes = native_workspace.collect_changes(state["project"], state, task["write_paths"], resolved_conflicts=[])
        actual = self._native_metadata_observation(state, changes, task["write_paths"], [])
        if self._unexpected_outside(changes, expected, state) or actual["files"] != expected["files"]:
            raise RoomError("native_recovery_unpublished_changes")
        self.store.finish_job(job["id"], session_id=identity, message=parsed["message"], usage=usage,
                              team_commands=commands, native_partial_inspection=expected)

    def _finish_native_readonly_discussion(self, job, parsed, identity, usage, observation):
        if (any(parsed[key] for key in ("commands", "files", "edits", "resolved_conflicts", "unchanged_paths"))
                or parsed["base_revision"] != job["artifact_base_revision"]
                or self._native_permission(job) not in {"plan", "read_only"}
                or observation.get("permission") != self._native_permission(job)):
            raise RoomError("native_recovery_binding_changed")
        task = next(task for task in self.store.snapshot(job["room_id"])["team"]["tasks"]
                    if task["id"] == job["team"]["task_id"])
        state = self.store.native_workspace(job["room_id"], job["provider"])
        changes = native_workspace.collect_changes(state["project"], state, task["write_paths"], resolved_conflicts=[])
        actual = self._native_metadata_observation(state, changes, task["write_paths"], [])
        if changes["blocked"] or actual["files"] != job["native_readonly_discussion"]["files"]:
            raise RoomError("native_recovery_unpublished_changes")
        self.store.finish_job(job["id"], session_id=identity, message=parsed["message"], usage=usage, team_commands=[])

    async def _with_progress_channel(self, job, invoke, existing=False, path=None):
        """Run one native call with its display-only progress file watched.

        Nothing here may change the call's outcome. In particular the cleanup
        awaits nothing, so a second cancellation cannot replace the transport's
        CancelledError and lose its cleanup receipt. A call followed again
        after a restart (existing) keeps the file it was started with, and a
        call left running for the next service keeps its file.
        """
        if not existing:
            try:
                path = job_progress.create_progress_file(self.workspace.parent / "native-progress")
            except (OSError, ValueError):
                return await invoke({})
        elif path is None:
            return await invoke({})
        watcher = asyncio.create_task(self._watch_progress_file(job, path))
        team = job.get("team") or {}
        if job.get("room_id") and job.get("provider"):
            self._call_inboxes[job["id"]] = {"room": job["room_id"], "provider": job["provider"], "path": path,
                                             "phase": team.get("job_phase"), "task_id": team.get("task_id")}
            self._watch_machine_while_calls_run()
            self._keep_state_warm(job["room_id"])
            # Whatever arrived for this task's holder while nothing of it was running.
            self._carry_requests_to_holders(job["room_id"])
        detached = False
        try:
            return await invoke({"progress_file": path})
        except asyncio.CancelledError as error:
            detached = getattr(error, "native_detached", False) is True
            raise
        finally:
            self._call_inboxes.pop(job["id"], None)
            self._call_pids.pop(job["id"], None)
            self._machine_watch.forget(job["id"])
            watcher.cancel()
            if not detached:
                job_progress.remove_progress_file(path)

    def _read_call_record(self, directory):
        """What this service wrote about a call it launched (job.json), or None."""
        try:
            info = os.lstat(directory / "job.json")
            if not stat.S_ISREG(info.st_mode):
                return None
            record = json.loads((directory / "job.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError, RecursionError):
            return None
        if (not isinstance(record, dict) or record.get("version") != _CALL_RECORD_VERSION
                or not all(isinstance(record.get(key), str) for key in ("job_id", "room_id", "provider", "prompt", "cwd"))
                or not isinstance(record.get("job"), dict) or record["job"].get("id") != record["job_id"]
                or record["job"].get("mode") != "native_project" or not isinstance(record["job"].get("team"), dict)
                or not (record.get("progress_file") is None or isinstance(record["progress_file"], str))
                or not isinstance(record.get("counters"), dict)):
            return None
        return {**record, "directory": directory}

    def _find_resumable_calls(self):
        """The calls the previous service left running that this one can follow again.

        Returns ({(room, member): record}, [call directories to end and remove],
        rooms to keep). A room is kept running only when every call working in
        it can be followed and nothing else of it was under way; any other room
        is settled by store.recover as before, and its calls are ended.
        """
        try:
            directories = list(self._native_calls_dir.iterdir())
        except OSError:
            return {}, [], frozenset()
        unfinished = self.store.unfinished_work()
        jobs = unfinished["jobs"]
        found, abandoned, doubled = {}, [], set()
        for directory in directories:
            record = self._read_call_record(directory)
            job = jobs.get(record["job_id"]) if record is not None else None
            if (job is None or job["status"] != "working" or (job["room_id"], job["provider"]) != (record["room_id"], record["provider"])
                    or native_adapters.inspect_native_call(directory) is None):
                abandoned.append(directory)
            elif record["job_id"] in found or record["job_id"] in doubled:
                # Two launches for one job: which came last is not known.
                doubled.add(record["job_id"])
                abandoned.append(directory)
            else:
                found[record["job_id"]] = record
        for job_id in doubled:
            abandoned.append(found.pop(job_id)["directory"])
        working = {}
        for job_id, job in jobs.items():
            if job["status"] == "working":
                working.setdefault(job["room_id"], []).append(job_id)
        kept = frozenset(room for room, ids in working.items()
                         if room not in unfinished["executing"] and all(job_id in found for job_id in ids))
        resumable = {}
        for record in found.values():
            if record["room_id"] in kept:
                resumable[(record["room_id"], record["provider"])] = record
            else:
                abandoned.append(record["directory"])
        return resumable, abandoned, kept

    def _sweep_abandoned_calls(self):
        """End what calls no service will follow left running, then remove their records."""
        remaining = []
        for directory in self._abandoned_calls:
            try:
                alive = native_adapters.end_native_call(directory)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                alive = True
            if alive:
                remaining.append(directory)
                continue
            record = self._read_call_record(directory)
            if record is not None and record["progress_file"] is not None:
                progress = Path(record["progress_file"])
                if progress.parent == self.workspace.parent / "native-progress":
                    job_progress.remove_progress_file(progress)
            native_adapters.remove_native_call(directory)
        self._abandoned_calls = remaining

    def _resume_detached_calls(self, room_id=None):
        """Start following again the calls the previous service left running (all, or one room's)."""
        rooms = set()
        for key, record in list(self._resumable.items()):
            task = self._workers.get(key)
            if (room_id is not None and key[0] != room_id) or (task is not None and not task.done()):
                continue
            del self._resumable[key]
            task = asyncio.create_task(self._work(key[0], key[1], resume=record))
            self._workers[key] = task
            task.add_done_callback(self._worker_done)
            rooms.add(key[0])
        if room_id is None:
            for room in rooms:
                # The other members go on as after any finished call.
                self._wake(room)
        return rooms

    def _durable_kwargs(self, job, adapter, prompt, cwd, progress_kwargs, counters):
        """A record that lets the next service follow this call, as invoke_native's durable; {} for none.

        Kimi and other ACP partners answer their CLI's requests while it runs,
        so their calls cannot go on without this service and are not recorded.
        """
        if not self._native_durable or adapter not in {"claude", "codex"}:
            return {}
        self._release_native_call(job)  # The last launch's result has been taken.
        directory = None
        try:
            self._native_calls_dir.mkdir(mode=0o700, exist_ok=True)
            info = os.lstat(self._native_calls_dir)
            if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
                return {}
            directory = self._native_calls_dir / str(uuid4())
            directory.mkdir(mode=0o700)
            progress = progress_kwargs.get("progress_file")
            # Strict JSON: a call whose job cannot be written whole is not one to follow later.
            text = json.dumps({"version": _CALL_RECORD_VERSION, "job_id": job["id"], "room_id": job["room_id"],
                               "provider": job["provider"], "job": job, "prompt": prompt, "cwd": str(cwd),
                               "progress_file": str(progress) if progress is not None else None,
                               "counters": counters}, ensure_ascii=False, allow_nan=False)
            descriptor = os.open(directory / "job.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                file.write(text)
        except (OSError, TypeError, ValueError):
            if directory is not None:
                native_adapters.remove_native_call(directory)
            return {}
        call = native_adapters.NativeCall(directory)
        self._native_calls[job["id"]] = call
        self._worker_calls[(job["room_id"], job["provider"])] = call
        return {"durable": call}

    def _release_native_call(self, job):
        """Forget the record of a call whose result was taken: what of it still runs is ended, then it is removed."""
        call = self._native_calls.pop(job["id"], None)
        if call is None:
            return
        key = (job.get("room_id"), job.get("provider"))
        if self._worker_calls.get(key) is call:
            del self._worker_calls[key]
        self._abandoned_calls.append(call.directory)
        self._sweep_abandoned_calls()

    def _resumed_call(self, job, record, provider):
        """What a call followed again needs to go on as if this service had launched it."""
        call = native_adapters.NativeCall(record["directory"])
        self._native_calls[job["id"]] = call
        self._worker_calls[(job["room_id"], job["provider"])] = call
        spec = self.registry.get(provider)
        if spec is None or spec.adapter != job.get("adapter"):
            # Its result could not be read as this partner's: what it left running is ended.
            raise RoomError("agent_unavailable")
        settings = job.get("runtime_settings")
        choice = call_choice(settings, partner_of(provider), spec.adapter)
        runtime_kwargs = {"runtime_settings": choice} if choice else {}
        if job["team"]["job_phase"] == "work":
            key = (job["room_id"], job["provider"], job["team"]["run_id"], job["team"]["task_id"])
            self._task_leftovers[key] = job.get("native_leftover") or {}
        return spec, Path(record["cwd"]), record["prompt"], seconds_available(job["deadline"], self.clock()), runtime_kwargs

    def _resume_operation(self, job, record):
        """Follow again a call the previous service launched; its result is the call's result."""
        call = self._native_calls[job["id"]]
        self.store.record_native_call_resumed(job["id"])
        pid = native_adapters.call_cli_pid(call.directory)
        if pid is not None:
            self._call_pids[job["id"]] = pid
        progress = Path(record["progress_file"]) if record["progress_file"] is not None else None
        if progress is not None and progress.parent != self.workspace.parent / "native-progress":
            progress = None

        async def follow(_progress_kwargs):
            try:
                return await self.native_resume(
                    call, on_activity=lambda event, bound_job=job: self._record_native_event(bound_job, event))
            except native_adapters.NativeCallLost:
                # It could be followed when this service started and is gone now:
                # its outcome is unknown, as for a process that died.
                confirmed = await asyncio.to_thread(self._end_lost_call, call.directory)
                observation = {"agent": job.get("adapter"), "permission": self._native_permission(job),
                               "tool_calls": 0, "tool_results": 0, "side_effects_possible": True,
                               "cleanup_confirmed": confirmed, "exit_code": None, "receipt_path": None}
                return {"session_id": job["session_id"], "status": "failed", "failure_code": "native_process_or_protocol_failure",
                        "text": "", "usage": None, "events": [], "cleanup_confirmed": confirmed, "native_execution": observation}
        return self._with_progress_channel(job, follow, existing=True, path=progress)

    @staticmethod
    def _end_lost_call(directory):
        for _ in range(50):
            try:
                if not native_adapters.end_native_call(directory):
                    return True
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
            time.sleep(0.2)
        return False

    def _room_detachable(self, room_id):
        """Every running worker of the room is in a call that can go on without this service, and nothing else runs."""
        execution, capture = self._executions.get(room_id), self._captures.get(room_id)
        handoff = self._quota_handoff_tasks.get(room_id)
        if ((execution is not None and not execution.done()) or (capture is not None and not capture[0].done())
                or (handoff is not None and not handoff.done())):
            return False
        workers = self._room_callers(room_id)
        return bool(workers) and all(self._worker_calls.get(key) is not None and self._worker_calls[key].following
                                     for key in workers)

    def _room_launching(self, room_id):
        """Every running worker of the room has a call that can run on, and one is still starting."""
        workers = self._room_callers(room_id)
        return bool(workers) and all(self._worker_calls.get(key) is not None for key in workers)

    def _room_callers(self, room_id):
        """The room's running workers, without those only reading a private tree for a tidy task
        (a free partner's worker, the look before a round is assessed): stopping them loses nothing."""
        return [key for key, task in self._workers.items()
                if key[0] == room_id and not task.done() and key[1] != self._TIDY_SWEEP
                and (self._worker_calls.get(key) is not None or key not in self._tree_readers)]

    async def _detach_native_calls(self):
        """Leave the calls of rooms that can go on without this service running; the rooms they are in."""
        candidates = {key[0] for key, task in self._workers.items()
                      if not task.done() and self._worker_calls.get(key) is not None}
        if not candidates:
            return set()
        try:
            executing = self.store.unfinished_work()["executing"]
        except Exception:
            return set()
        # A room with any other work under way is stopped as before: the next
        # service would not take it up again (see _find_resumable_calls).
        candidates -= executing
        limit = time.monotonic() + _DETACH_WAIT_SECONDS
        while True:
            ready = {room_id for room_id in candidates if self._room_detachable(room_id)}
            if (time.monotonic() >= limit
                    or not any(self._room_launching(room_id) for room_id in candidates - ready)):
                break
            await asyncio.sleep(0.05)
        tasks = []
        for key, task in list(self._workers.items()):
            if key[0] in ready and not task.done():
                call = self._worker_calls.get(key)
                if call is not None:
                    call.detach()
                task.cancel()
                tasks.append(task)
        if tasks:
            await asyncio.wait(tasks, timeout=10)
        return ready

    def _hand_to_running_calls(self, room_id, partners, heading, text, *, kind, author, key=None, task_id=None):
        """Append something to the inbox of each of these partners' running work calls. Never raises."""
        delivered = []
        try:
            for job_id, call in list(self._call_inboxes.items()):
                if (call["room"] != room_id or call["phase"] != "work" or partner_of(call["provider"]) not in partners
                        or task_id is not None and call["task_id"] != task_id):
                    continue
                mark = (str(call["path"]), key) if key is not None else None
                if mark in self._handed:
                    continue
                if job_progress.append_inbox(call["path"], heading, _visible(text)):
                    if mark is not None:
                        if len(self._handed) > 5000:
                            self._handed.clear()
                        self._handed.add(mark)
                    self.store.record_call_inbox(job_id, kind, author, task_id=call["task_id"])
                    delivered.append(job_id)
        except Exception:
            pass
        return delivered

    def _carry_requests_to_holders(self, room_id):
        """A help request or block that names a file a working task holds goes to that task's own running call.

        The partner asked may be answered by another of its sessions, which can
        only advise; the session doing the task is the one that can change the file.
        """
        try:
            for request in self.store.requests_on_held_files(room_id):
                digest = hashlib.sha256(request["text"].encode()).hexdigest()
                heading = (f"Request from {partner_of(request['owner']) or 'a partner'} (task {request['task_id']}) about "
                           f"{', '.join(request['paths'])}, which your task {request['holder_task_id']} holds")
                self._hand_to_running_calls(room_id, {partner_of(request["holder"])}, heading, request["text"],
                                            kind="held_file_request", author=partner_of(request["owner"]) or "system",
                                            key=("request", request["task_id"], digest), task_id=request["holder_task_id"])
        except Exception:
            pass

    async def _watch_progress_file(self, job, path):
        throttle = job_progress.ProgressThrottle()
        while True:
            await asyncio.sleep(PROGRESS_POLL_SECONDS)
            try:
                text = await asyncio.to_thread(job_progress.read_progress_line, path, redact=_visible)
                now = self.clock()
                if throttle.due(text, now) and self.store.record_native_progress_status(job["id"], text):
                    throttle.mark(text, now)
            except Exception:
                # Display only: a failed read or write waits for the next tick.
                continue

    def _user_language(self, room_id, job):
        """The language of the user's own goal, named so a compacted session keeps it."""
        objective = self.store.snapshot(room_id, events=False).get("objective") or {}
        return language_of(objective.get("original_goal") or job.get("goal"))

    def _record_native_event(self, job, event):
        if event.get("type") == "native_progress":
            if not isinstance(event.get("text"), str):
                return
            visible = _byte_excerpt(_visible(event["text"]), 16 * 1024)
            original = event.get("original_characters")
            self.store.record_native_progress(job["id"], {**event, **visible,
                "truncated": event.get("truncated") is True or visible["truncated"],
                "original_characters": original if type(original) is int and original >= len(event["text"]) else len(event["text"])})
        elif event.get("type") == "native_tool":
            self.store.record_native_activity(job["id"], event)
        elif event.get("type") == "native_model_retrying":
            attempt = event.get("attempt")
            if type(attempt) is int and attempt > 0:
                self.store.record_model_retrying(job["id"], attempt)
        elif event.get("type") == "native_tool_interrupted":
            idle = event.get("idle_seconds")
            self.store.record_tool_interrupted(job["id"], reason="idle", commands=1,
                                               idle_seconds=idle if type(idle) is int and idle >= 0 else None)

    async def _work(self, room_id, provider, resume=None):
        while not self._closed:
            record, resume = resume, None
            if record is None:
                if not self.store.queued_for(room_id, provider):
                    if await self._tidy_private_changes(room_id, provider):
                        continue  # Its task was handed out to it just now.
                    if self.store.queued_for(room_id, provider):
                        # Work was handed to it while its tree was read: a wake meanwhile saw this
                        # worker alive and started none, so this one takes the call.
                        continue
                    self._maybe_execute(room_id)
                    return
                try:
                    await self._guard_availability([partner_of(provider)])
                except RoomError as error:
                    if error.code not in {"agent_quota_exhausted", "agent_quota_unconfirmed"}:
                        raise
                    if not self._retire_quota(room_id, provider, error.code):
                        self.store.block_dispatch(room_id, provider, error.code)
                    else:
                        self._wake(room_id)
                    return
                bound_identity = self.partner_manager.account_identity(provider) if self.partner_manager is not None else None
                home = self._partner_home(provider)
                endpoint = self._partner_endpoint(provider)
                job = self.store.claim(room_id, provider)
                if job is None:
                    self._maybe_execute(room_id)
                    return
                self._held_jobs[asyncio.current_task()] = (room_id, job["id"])
                if job.get("mode") == "native_project":
                    job["partner_handoff_inspection"] = self.store.partner_inspection(job["id"])
            else:
                # A call the previous service left running: its job was claimed then.
                bound_identity = self.partner_manager.account_identity(provider) if self.partner_manager is not None else None
                home = self._partner_home(provider)
                endpoint = self._partner_endpoint(provider)
                job = record["job"]
                self._held_jobs[asyncio.current_task()] = (room_id, job["id"])
            invoked = False
            cleanup_confirmed = True
            retire_reason = None
            native = job.get("mode") == "native_project"
            detached = False
            try:
                if record is None:
                    cwd = self.workspace / room_id / provider
                    if cwd.is_symlink() or cwd.parent.is_symlink():
                        raise RoomError("invalid_workspace")
                    cwd.mkdir(mode=0o700, parents=True, exist_ok=True)
                    remaining = seconds_available(job["deadline"], self.clock())
                    timeout = remaining
                    if timeout is not None and timeout <= 0:
                        raise RoomError("deadline_exceeded")
                    spec = self.registry.get(provider)
                    if spec is None or (job.get("adapter") and job["adapter"] != spec.adapter):
                        raise RoomError("agent_unavailable")
                    if job["session_id"] and self._session_home(room_id, provider, job["session_id"]) != home:
                        # The session lives in the other login's home. Resuming it
                        # under this account would fail or cross accounts.
                        raise RoomError("partner_account_home_changed")
                    settings = job.get("runtime_settings")
                    choice = call_choice(settings, partner_of(provider), spec.adapter)
                    runtime_kwargs = {"runtime_settings": choice} if choice else {}
                    if runtime_kwargs and not spec.supports_runtime_settings:
                        raise RoomError("runtime_settings_unsupported")
                    if native:
                        await self._refresh_machine()
                    prompt = self._prompt(job)
                    if native:
                        job["native_partial_inspection"] = self.store.native_partial_inspection(job["id"])
                        job["native_readonly_discussion"] = next((event["observation"] for event in reversed(
                            self.store.snapshot(room_id)["events"]) if event["kind"] == "native_readonly_discussion"
                            and event.get("job_id") == job["id"]), None)
                        job["native_base_revision"] = job["artifact_base_revision"]
                        workspace = await self._native_workspace_for_job(job)
                        # One task's work may take several calls in a run (a corrected
                        # reply, a resume after help): what the first of them found
                        # already changed is what none of them made.
                        key = (room_id, job["provider"], job["team"]["run_id"], job["team"]["task_id"])
                        if job["team"]["job_phase"] != "work" or key not in self._task_leftovers:
                            leftover = await asyncio.to_thread(self._native_leftover, workspace)
                            if job["team"]["job_phase"] == "work":
                                if len(self._task_leftovers) > 2000:
                                    self._task_leftovers.clear()
                                self._task_leftovers[key] = leftover
                        job["native_leftover"] = self._task_leftovers[key] if job["team"]["job_phase"] == "work" else leftover
                        if job["team"]["job_phase"] == "work" and self.store.is_private_tidy(room_id, job["team"]["task_id"]):
                            job["private_tidy"] = await asyncio.to_thread(self._private_tidy_brief, job, workspace)
                        cwd = Path(workspace["project"])
                        job["earlier_session_log"] = self._earlier_session_log(job, spec.adapter, cwd)
                        await self._refresh_machine()  # calls that started while this one was prepared
                        prompt = self._prompt(job)
                        task = next((item for item in self.store.snapshot(room_id, events=False)["team"]["tasks"] if item["id"] == job["team"]["task_id"]), None)
                        selected = set(task["write_paths"]) if task else set()
                        job["native_binding"] = {"revision": job["artifact_inspected_revision"],
                            "digest": project_state(self._project(room_id), job["artifact_inspected_revision"])[1],
                            "index_sha256": workspace["index_sha256"], "task_id": job["team"]["task_id"],
                            "result_version": job["team"]["result_version"],
                            "files": [{"path": entry["path"], "sha256": entry["sha256"]} for entry in workspace["files"] if entry["path"] in selected]}
                        remaining = seconds_available(job["deadline"], self.clock())
                        if remaining is not None and remaining <= 0:
                            raise RoomError("deadline_exceeded")
                        timeout = remaining
                    if job.get("checkpoint_context") is not None:
                        self.store.bind_checkpoint_context(job["id"], job["checkpoint_context"])
                    if not native:
                        invoked = True
                        cleanup_confirmed = False
                else:
                    invoked, cleanup_confirmed = True, False
                    spec, cwd, prompt, timeout, runtime_kwargs = self._resumed_call(job, record, provider)
                def begin_call():
                    if native:
                        from .room_response_schema import native_room_response_schema
                        schema = native_room_response_schema(spec.adapter,
                            member_ids=self.store.partner_ids(room_id), provider=partner_of(provider),
                            team_phase=job["team"]["job_phase"], can_propose=partner_of(provider) == job["team"]["plan_author"])
                        receipt_dir = self.workspace.parent / "native-receipts" / room_id
                        permission = self._native_permission(job)
                        language = self._user_language(room_id, job) if self._native_names_language else None
                        language_kwargs = {"user_language": language} if language else {}
                        operation = self._with_progress_channel(job, lambda progress_kwargs: self.native_invoke(
                            spec.adapter, prompt, cwd, session_id=job["session_id"], timeout=timeout,
                            permission=permission, response_schema=schema,
                            on_activity=lambda event, bound_job=job: self._record_native_event(bound_job, event),
                            on_process=lambda pid, bound_job=job: self._note_call_process(bound_job, pid),
                            receipt_dir=receipt_dir,
                            **progress_kwargs, **runtime_kwargs, **language_kwargs,
                            **({"context_file": Path(job["context_file"])}
                               if job.get("context_file") and self._native_context_file else {}),
                            **({"earlier_session_log": Path(job["earlier_session_log"])}
                               if job.get("earlier_session_log") and self._native_earlier_log else {}),
                            **self._durable_kwargs(job, spec.adapter, prompt, cwd, progress_kwargs, {
                                "attempts": attempts, "outages": outages, "outage_work": outage_work,
                                "provider_waits": provider_waits})))
                    elif self.invoke is not None:
                        operation = self.invoke(provider, prompt, cwd, session_id=job["session_id"], timeout=timeout, **runtime_kwargs)
                    elif spec.invoke_structured is not None:
                        from .room_response_schema import response_schema
                        team_schema = ({"team_phase": job["team"]["job_phase"],
                                        "can_propose": partner_of(provider) == job["team"]["plan_author"]}
                                       if job.get("team") else {})
                        schema = response_schema(project=job.get("mode") in PROJECT_MODES,
                                                 member_ids=self.store.partner_ids(room_id), provider=partner_of(provider),
                                                 collaboration=bool(job.get("team")),
                                                 folder=job.get("mode") == "project_folder", **team_schema)
                        operation = spec.invoke_structured(prompt, cwd, session_id=job["session_id"],
                                                           timeout=timeout, response_schema=schema, **runtime_kwargs)
                    else:
                        operation = spec.invoke(prompt, cwd, session_id=job["session_id"], timeout=timeout, **runtime_kwargs)
                    return self._with_account_home(spec.adapter, home, operation, endpoint)
                attempts = 0
                outages, outage_work, provider_waits = 0, None, 0
                if record is not None:
                    counters = record["counters"]
                    attempts, outages, provider_waits = (
                        value if type(value := counters.get(name)) is int and value >= 0 else 0
                        for name in ("attempts", "outages", "provider_waits"))
                    outage_work = counters["outage_work"] if isinstance(counters.get("outage_work"), dict) else None
                following = record
                while True:
                    if following is not None:
                        operation, following = self._resume_operation(job, following), None
                    else:
                        operation = begin_call()
                    # The transport owns any deadline the user set and its process-group
                    # cleanup. A second equal wait_for can erase its cancellation receipt.
                    invoked = True
                    cleanup_confirmed = False
                    try:
                        result = await operation
                    except asyncio.CancelledError as error:
                        if endpoint is not None and getattr(error, "native_detached", False) is not True:
                            self._record_api_call(provider, error, runtime_kwargs)
                        raise
                    except Exception as error:
                        self._release_native_call(job)
                        if endpoint is not None:
                            self._record_api_call(provider, error, runtime_kwargs)
                        # An unreadable key stays unreadable a moment later.
                        if (attempts >= _PREFLIGHT_RETRIES or isinstance(error, adapters.ApiKeyUnavailable)
                                or not preflight_failed(job["session_id"], error=error)):
                            raise
                        evidence = error.native_execution
                    else:
                        self._release_native_call(job)
                        if endpoint is not None:
                            self._record_api_call(provider, result, runtime_kwargs)
                        if outage_work is not None and isinstance(result.get("native_execution"), dict):
                            # One call to the reader: what the cut-off part did counts with the rest.
                            observation = result["native_execution"]
                            for key in ("tool_calls", "tool_results"):
                                if type(observation.get(key)) is int and type(outage_work.get(key)) is int:
                                    observation[key] += outage_work[key]
                            if outage_work.get("side_effects_possible"):
                                observation["side_effects_possible"] = True
                        if native and outages < _CONNECTION_RETRIES and self._connection_lost(job, result):
                            # The session is intact and nothing is running: wait for the
                            # network and let the same call go on, instead of stopping the room.
                            outages += 1
                            invoked, cleanup_confirmed = False, True
                            outage_work = result["native_execution"]
                            self._retain_native_session_identity(job, outage_work, result["session_id"])
                            self.store.record_call_retry(job["id"], outages, CONNECTION_LOST)
                            await self._wait_for_connection(job, outages)
                            timeout = seconds_available(job["deadline"], self.clock())
                            job["session_id"] = result["session_id"]
                            if self._retry_in_full(job, result):
                                prompt = CONNECTION_RESTORED_NOTICE + job.pop("prompt_in_full")
                            elif outages == 1:
                                prompt = CONNECTION_RESTORED_NOTICE + prompt
                            self.store.record_call_retry(job["id"], outages, "connection_restored")
                            continue
                        if (native and provider_waits < len(_PROVIDER_RETRY_SECONDS)
                                and self._provider_error_resumable(job, result)
                                # Another partner can take the task now: hand it over instead of waiting.
                                and not self._failure_handoff(job, result, result["failure_code"])):
                            provider_waits += 1
                            invoked, cleanup_confirmed = False, True
                            outage_work = result["native_execution"]
                            self._retain_native_session_identity(job, outage_work, result["session_id"])
                            self.store.record_call_retry(job["id"], provider_waits, "provider_error")
                            await asyncio.sleep(_provider_retry_delay(provider_waits))
                            timeout = seconds_available(job["deadline"], self.clock())
                            if timeout is not None and timeout <= 0:
                                raise RoomError("deadline_exceeded")
                            job["session_id"] = result["session_id"]
                            if provider_waits == 1 and outages == 0:
                                prompt = PROVIDER_ERROR_NOTICE + prompt
                            self.store.record_call_retry(job["id"], provider_waits, "provider_resumed")
                            continue
                        died = reply_call_died(job, result)
                        limited = rate_limited_cleanly(result)
                        if attempts >= _PREFLIGHT_RETRIES or not (died or limited or preflight_failed(job["session_id"], result=result)):
                            break
                        if died or limited:
                            attempts += 1
                            invoked, cleanup_confirmed = False, True
                            if self._retry_in_full(job, result):
                                prompt = job.pop("prompt_in_full")
                            if native and limited:
                                # Only so a room purge can find the session the refused call opened.
                                self._retain_native_session_identity(job, result["native_execution"], result.get("session_id"))
                            self.store.record_call_retry(job["id"], attempts, result["failure_code"])
                            await asyncio.sleep(_RATE_LIMIT_RETRY_DELAY_SECONDS if limited else _PREFLIGHT_RETRY_DELAY_SECONDS)
                            continue
                        evidence = result["native_execution"]
                        if native:
                            # Only so a room purge can find the empty session it left.
                            self._retain_native_session_identity(job, evidence, result.get("session_id"))
                    # The attempt left nothing running and no prompt was sent.
                    attempts += 1
                    invoked, cleanup_confirmed = False, True
                    self.store.record_preflight_retry(job["id"], attempts, evidence.get("failure_diagnostic"))
                    await asyncio.sleep(_PREFLIGHT_RETRY_DELAY_SECONDS)
                    remaining = seconds_available(job["deadline"], self.clock())
                    if remaining is not None and remaining <= 0:
                        raise RoomError("deadline_exceeded")
                    timeout = remaining
                preflight = preflight_failed(job["session_id"], result=result)
                observation = result.get("native_execution") or {} if native else {}
                cleanup_confirmed = (result.get("cleanup_confirmed") is True and observation.get("cleanup_confirmed") is True if native else
                                     result.get("failure_code") != "process_or_output_failure")
                if native:
                    self.store.record_native_execution(job["id"], observation, result.get("status"), job.get("native_binding"))
                    self._retain_native_session_identity(job, observation, result.get("session_id"))
                    if not cleanup_confirmed:
                        raise RoomError("native_cleanup_unconfirmed")
                    if result.get("failure_code") == "native_permission_required" and isinstance(result.get("native_question"), str):
                        self.store.finish_job(job["id"], session_id=result.get("session_id"),
                                              error="native_permission_required", native_question=result["native_question"])
                        current = self._snapshot(room_id).get("current_run")
                        if current is not None:
                            self.store.require_task_decision(room_id, {"run_id": current["id"], "revision": current["revision"], "digest": current["digest"]},
                                                             native_question=result["native_question"])
                        continue
                if (result.get("failure_code") == "subscription_limit_reached" and self.partner_manager is not None
                        and spec.native_account_status and self.invoke is None):
                    try:
                        await self.partner_manager.record_subscription_limit(provider, bound_identity)
                    except (PartnerError, OSError, ValueError, RuntimeError):
                        # Failure to bind a global limit must not conceal the
                        # actual room-level native failure or invent a login.
                        pass
                if (result.get("failure_code") == "subscription_limit_reached"
                        and cleanup_confirmed
                        and (not native or not observation.get("side_effects_possible")
                             or self._quota_left_tree_unchanged(job))
                        and self.store.finish_quota_job(job["id"])):
                    retire_reason = "subscription_limit_reached"
                elif (result.get("failure_code") == "api_key_rejected" and endpoint is not None and cleanup_confirmed
                        and not observation.get("side_effects_possible")
                        and self.store.finish_quota_job(job["id"], "agent_quota_exhausted")):
                    # The provider refused the key: the partner cannot work until
                    # the user fixes it, so its task goes to the others, the way
                    # a reached spending cap hands it over.
                    retire_reason = "agent_quota_exhausted"
                elif (rate_limited_cleanly(result)
                        and self.store.finish_quota_job(job["id"], NATIVE_PREFLIGHT_FAILED, peer_required=True)):
                    # Still rate limited after a pause, and the refused prompt never
                    # reached a model: like a call that failed before its prompt was
                    # sent, the partner leaves this objective and the others carry on.
                    retire_reason = NATIVE_PREFLIGHT_FAILED
                elif preflight and self.store.finish_quota_job(job["id"], NATIVE_PREFLIGHT_FAILED, peer_required=True):
                    retire_reason = NATIVE_PREFLIGHT_FAILED
                elif (account_refused_cleanly(result)
                        and self.store.finish_quota_job(
                            job["id"], PARTNER_ACCOUNT_REFUSED,
                            message=_visible(result["provider_said"])[:1000]
                            if isinstance(result.get("provider_said"), str) else "")):
                    # One partner's account refusing it is that partner's
                    # trouble: it leaves this objective with what its provider
                    # said shown as its message, and the others carry on, or
                    # wait for their own quota. Stopping here interrupted
                    # partners in the middle of work. Only with nobody able to
                    # take its work does the room stop for the user.
                    retire_reason = PARTNER_ACCOUNT_REFUSED
                else:
                    self._finish(job, result)
                    self._carry_requests_to_holders(room_id)
            except asyncio.CancelledError as error:
                if getattr(error, "native_detached", False) is True:
                    # The service is stopping and the call runs on: the next
                    # service follows it and settles this job.
                    detached = True
                    raise
                # invoke owns process-group termination; the caller awaits this task before confirmation.
                if native and invoked:
                    observation = getattr(error, "native_execution", {})
                    self.store.record_native_execution(job["id"], observation, "cancelled", job.get("native_binding"))
                    self._retain_native_session_identity(job, observation)
                partner_operation = self.store.partner_interruption(job["id"])
                if partner_operation:
                    self.store.finish_partner_interruption(job["id"], partner_operation["id"], invoked=invoked)
                else:
                    # Cancelling a call that resumed a known session leaves that
                    # session where it was. Outside a native project a fresh
                    # call has no session to doubt: the next call starts anew.
                    confirmed = (getattr(error, "cleanup_confirmed", False) is True
                                 or getattr(error, "native_execution", {}).get("cleanup_confirmed") is True)
                    settled = (not native and invoked and (bool(job.get("team")) if job["session_id"] is None else confirmed))
                    self.store.finish_job(job["id"], error="invoke_interrupted", uncertain=invoked,
                                          **({"identity_uncertain": False} if settled else {}))
                cleanup_confirmed = (getattr(error, "native_execution", {}).get("cleanup_confirmed") is True
                                     if native and invoked else True)
                raise
            except asyncio.TimeoutError as error:
                if native:
                    observation = getattr(error, "native_execution", {})
                    self.store.record_native_execution(job["id"], observation, "failed", job.get("native_binding"))
                    self._retain_native_session_identity(job, observation)
                cleanup_confirmed = (getattr(error, "native_execution", {}).get("cleanup_confirmed") is True
                                     if native else True)
                self.store.finish_job(job["id"], error="deadline_exceeded", uncertain=True)
            except RoomError as error:
                self.store.finish_job(job["id"], error=error.code, uncertain=invoked)
            except (ProjectWorkspaceError, native_workspace.NativeWorkspaceError) as error:
                self.store.finish_job(job["id"], error=error.code,
                                      uncertain=invoked or error.code == "project_commit_unconfirmed")
            except Exception as error:
                preflight = preflight_failed(job["session_id"], error=error)
                if native and getattr(error, "native_execution", None):
                    self.store.record_native_execution(job["id"], error.native_execution, "failed")
                    self._retain_native_session_identity(job, error.native_execution)
                    cleanup_confirmed = error.native_execution.get("cleanup_confirmed") is True
                if not preflight:
                    self.store.finish_job(job["id"], error="invoke_failed", uncertain=invoked)
                else:
                    cleanup_confirmed = True
                    if self.store.finish_quota_job(job["id"], NATIVE_PREFLIGHT_FAILED, peer_required=True):
                        retire_reason = NATIVE_PREFLIGHT_FAILED
                    else:
                        self.store.finish_job(job["id"], error=NATIVE_PREFLIGHT_FAILED)
            finally:
                if not detached:
                    self._release_native_call(job)
                    if native:
                        # Its CLI has ended: nothing reads the call's context file any more.
                        job_progress.remove_context_file(self.workspace.parent / CONTEXT_DIRECTORY, job["id"])
                    if native and not invoked:
                        # The host never called the adapter; no new native session
                        # can exist for a failed/cancelled preparation or validation.
                        self.store.record_native_execution(job["id"], {
                            "never_started": True, "tool_calls": 0, "tool_results": 0,
                            "side_effects_possible": False, "cleanup_confirmed": True}, "not_started")
                    self.store.record_job_cleanup(job["id"], confirmed=cleanup_confirmed)
            # The call was settled above; from here an error is the room's, not this call's.
            self._held_jobs.pop(asyncio.current_task(), None)
            if retire_reason:
                self._retire_quota(room_id, provider, retire_reason)
            await self._refresh_active_quota_members(room_id)
            if job.get("team") and self.store.snapshot(room_id, events=False)["team"]["phase"] in {
                    "stopped", "unknown", "cancelled", "interrupted"}:
                await self._halt_team_peers(room_id)
                self._schedule_quota_handoff(room_id)
                return
            self._wake(room_id)

    def _dispatch_project(self, room_id):
        """The shared project's revision and files, as _snapshot reports them,
        without the rest of the room. Retiring a partner needs nothing else,
        and a full read of a large room for each retired partner on every
        wake kept the service busy for seconds."""
        light = self.store.snapshot(room_id, events=False)
        mode = light["room"]["mode"]
        if mode not in PROJECT_MODES:
            return None
        workspace = self._project(room_id)
        project = project_metadata(workspace)
        if mode == "native_project":
            paths = sorted({path for task in (light.get("team") or {}).get("tasks", []) for path in task["write_paths"]})
            changed = {file["path"]: file for file in project["files"]}
            changed.update({file["path"]: changed.get(file["path"], file) for file in _metadata_in_batches(workspace, paths)})
            project["files"] = list(changed.values())
        return project

    def _retire_quota(self, room_id, provider, reason):
        project = self._dispatch_project(room_id)
        handled = self.store.retire_quota(room_id, provider, reason,
                                          files=project["files"] if project else (), revision=project["revision"] if project else None)
        if handled and not is_lane(provider):
            # Its parallel sessions run on the same account. One with a call running settles that call
            # itself; an idle one would keep its unfinished task where nobody is left to work on it.
            for lane in self.store.idle_parallel_sessions(room_id, provider):
                self.store.retire_quota(room_id, lane, reason, files=project["files"] if project else (),
                                        revision=project["revision"] if project else None)
        elif (handled and self.store.session_idle(room_id, partner_of(provider))
              and (reason == PARTNER_ACCOUNT_REFUSED or reason in {"agent_quota_exhausted", "subscription_limit_reached"}
                   and not self.store.others_available(room_id, partner_of(provider)))):
            # Parallel sessions share the account. One it refused is refused for them all. Out of quota, the
            # partner's own session still answers for itself while others are here: it may be the only one
            # who can review them. Alone, its result would wait for a review nobody can give, not for quota.
            return self._retire_quota(room_id, partner_of(provider), reason)
        return handled

    async def _halt_team_peers(self, room_id):
        """Freeze dispatch is owned by the store; await only our real processes."""
        current = asyncio.current_task()
        peers = [worker for (room, _), worker in self._workers.items()
                 if room == room_id and worker is not current and not worker.done()]
        execution = self._executions.get(room_id)
        if execution is not None and not execution.done():
            peers.append(execution)
        for peer in peers:
            peer.cancel()
        if peers:
            _, pending = await asyncio.wait(peers, timeout=14)
            if pending:
                self.store.finish_stop(room_id, confirmed=False, final_status="unknown")

    @staticmethod
    def _plain_help(snapshot, job, command):
        """Turn a repair request the host cannot route into ordinary help, in place.

        Goes to the peer the partner named, else to whoever holds one of the
        files in an unfinished task, else to any other member.
        """
        paths = command.pop("repair_paths")
        members = [member["id"] for member in snapshot["team"]["members"] if member["id"] != job["provider"]]
        if command.get("to") not in members:
            wanted = {path.casefold() for path in paths}
            holders = [task["owner"] for task in snapshot["team"]["tasks"]
                       if task.get("owner") in members and task["status"] not in {"accepted", "self_checked", "withdrawn"}
                       and wanted.intersection(path.casefold() for path in task.get("write_paths") or ())]
            command["to"] = (holders or members or [None])[0]
        command["text"] = (command["text"] + "\n\nFiles named in this request: " + ", ".join(paths)
                           + ". The host scheduled no repair task for them: they are not shared text files with a "
                           "member owner. Whoever may write them decides how to change them.")

    def _validate_team_result(self, job, parsed):
        if job["team"]["job_phase"] == "work":
            # A work reply may settle only its own task. An extra terminal for
            # another task (e.g. finishing the parent it unblocked) is a
            # correctable response shape, not a permission breach that
            # should stop the whole objective.
            stray = [index for index, command in enumerate(parsed["commands"])
                     if command["type"] in {"complete", "request_help", "block"}
                     and command.get("task_id") != job["team"]["task_id"]]
            if stray:
                raise ResponseValidationError("invalid_team_commands", {"commands": [{
                    "index": index, "operation": parsed["commands"][index]["type"],
                    "constraint": "one_terminal_for_own_task"} for index in stray]})
        if not self.store.prevalidate_team_result(job["id"], parsed["commands"]):
            return False
        snapshot = self.store.snapshot(job["room_id"])
        task = next((item for item in snapshot["team"]["tasks"]
                     if item["id"] == job["team"]["task_id"]), None)
        project_mode = job["mode"] in PROJECT_MODES
        if read_only(job.get("work_mode"), job.get("runtime_settings")) and (parsed.get("files") or parsed.get("edits")):
            # Nothing is written yet: the partner resends with the content in its text.
            raise RoomError("team_files_forbidden")
        for index, command in enumerate(parsed["commands"]):
            if command["type"] in {"propose", "request_help"} and command["capability"] == "python" and not project_mode:
                raise RoomError("team_capability_unavailable")
            if command["type"] == "request_help" and command.get("repair_paths"):
                try:
                    self._native_repair_metadata(job, command["repair_paths"])
                except RoomError as error:
                    if error.code != "team_scope_conflict":
                        raise
                    # The host can only route a repair for shared text files a
                    # member owns. For anything else the request is still a
                    # request: it goes to a peer as ordinary help that names
                    # the files, instead of voiding the whole reply.
                    self._plain_help(snapshot, job, command)
        if not project_mode:
            return True
        files = parsed["files"]
        if files and (job["team"]["job_phase"] != "work" or task is None):
            raise RoomError("team_files_forbidden")
        # Validation above accepted this call's extend, so its paths are the task's own for this submission.
        extension = [path for path in _with_extension(task["write_paths"], self._extension_paths(job, parsed))
                     if path not in task["write_paths"]] if task else []
        allowed = set(task["write_paths"]) | set(extension) if task else set()
        if any(not isinstance(file, dict) or file.get("path") not in allowed for file in files):
            raise RoomError("team_scope_conflict")
        project = project_metadata(self._project(job["room_id"]))
        if job["mode"] == "native_project":
            paths = sorted({path for item in snapshot["team"]["tasks"] for path in item["write_paths"]} |
                           {path for command in parsed["commands"] if command["type"] == "propose" for path in command["write_paths"]}
                           | set(extension))
            metadata = {entry["path"]: entry for entry in project["files"]}
            for offset in range(0, len(paths), 16):
                metadata.update({entry["path"]: entry for entry in self._project(job["room_id"]).metadata_for_paths(paths[offset:offset + 16])})
            project["files"] = list(metadata.values())
        if not (job["mode"] == "project_files" and job["team"].get("run_number",1) == 1):
            existing_owners = {file["path"]:file["owner"] for file in project["files"]}
            proposed = {command["id"]:command for command in parsed["commands"] if command["type"] == "propose"}
            task_scopes = {item["id"]:item for item in snapshot["team"]["tasks"]}
            # A claim in the same reply as an adjust takes the task's narrowed paths.
            task_scopes.update({command["task_id"]: {**task_scopes[command["task_id"]], "write_paths": command["write_paths"]}
                                for command in parsed["commands"] if command["type"] == "adjust"})
            task_scopes.update(proposed)
            # Only a claim answering the user binds a task; one sent while planning is ignored.
            scopes = {command["task_id"]: task_scopes[command["task_id"]]["write_paths"]
                      for command in parsed["commands"] if command["type"] == "claim" and job["team"]["job_phase"] == "user"}
            self.store.authorize_claims(job["id"], scopes, project["files"], project["revision"])
        if extension:
            self.store.authorize_extension(job["id"], extension, project["files"], project["revision"])
        if job["mode"] == "project_files":
            selected = {file["path"] for file in project["files"]}
            if any(path not in selected for command in parsed["commands"] if command["type"] == "propose"
                   for path in command["write_paths"]) or any(path not in selected for path in extension):
                raise RoomError("team_scope_conflict")
        if job["mode"] != "native_project" and any(command["type"] == "complete" for command in parsed["commands"]):
            proposed = {file["path"] for file in files}
            # Snapshot metadata is sufficient for existence/ownership. Reading
            # an omitted new file would raise project_file_unavailable before
            # the complete-result gate could report the actual missing scope.
            existing = {file["path"]: file for file in project["files"]}
            grants = self.store.ownership_grant(job["id"])
            if any(path not in proposed and (path not in existing or existing[path]["owner"] != job["provider"]
                   and not (path in grants and grants[path]["sha256"] == existing[path]["sha256"]
                            and grants[path]["old_owner"] == existing[path]["owner"]))
                   for path in allowed):
                raise RoomError("team_result_missing")
        return True

    def _native_repair_metadata(self, job, paths):
        if job["mode"] != "native_project" or read_only(job.get("work_mode"), job.get("runtime_settings")):
            raise RoomError("permission_read_only")
        project = self._project(job["room_id"])
        current, digest = project_state(project)
        files = project.metadata_for_paths(paths)
        members = set(self.store.member_ids(job["room_id"]))
        if ({file["path"] for file in files} != set(paths)
                or any(file["owner"] not in members for file in files)):
            raise RoomError("team_scope_conflict")
        return {"revision": current["revision"], "digest": digest, "files": files}

    def _finish(self, job, result):
        self._keep_prompt_session(job, result)
        partner_operation = self.store.partner_interruption(job["id"])
        if partner_operation:
            self.store.finish_partner_interruption(job["id"], partner_operation["id"], invoked=True)
            return
        if not isinstance(result, dict):
            self.store.finish_job(job["id"], error="invalid_adapter_response", uncertain=True)
            return
        if preflight_failed(job["session_id"], result=result):
            # The prompt never left and nothing ran: no session or effect to doubt.
            self.store.finish_job(job["id"], error=NATIVE_PREFLIGHT_FAILED)
            return
        if reply_call_died(job, result):
            # Nothing was applied and the partner's session is where it was.
            self.store.finish_job(job["id"], session_id=job["session_id"], error=result["failure_code"])
            return
        text = ""
        if not job.get("team") and job.get("mode") not in PROJECT_MODES and isinstance(result.get("text"), str):
            text = _visible(result["text"])
        spec = self.registry.get(job["provider"])
        if spec is not None and job.get("adapter") and job["adapter"] != spec.adapter:
            self.store.finish_job(job["id"], error="session_identity_changed", uncertain=True)
            return
        try:
            identity = bounded_session_id(spec.normalize_session_id(result.get("session_id"))) if spec else None
        except Exception:
            identity = None
        if identity is None or (job["session_id"] and identity != job["session_id"]):
            self.store.finish_job(job["id"], message=text,
                                  error="session_identity_changed" if identity else "session_identity_unknown",
                                  uncertain=True)
            return
        usage = None
        values = {}
        if isinstance(result.get("usage"), dict):
            allowed = spec.usage_fields if spec else ()
            values = {key: value for key, value in result["usage"].items()
                      if key in allowed and type(value) is int and value >= 0}
        # How large the session's context is after this call, read from the tool's own session file.
        size = result.get("context_tokens") if type(result.get("context_tokens")) is int and result["context_tokens"] >= 0 else None
        if values or size is not None:
            usage = {"source": spec.usage_source if spec else None, "scope": "provider_reported_latest_result",
                     "job_id": job["id"], "values": values, "observed_at": self.clock()}
            last = result.get("last_iteration_usage")
            if values and isinstance(last, dict):
                usage["last_iteration"] = {key: value for key, value in last.items()
                                           if key in spec.usage_fields and type(value) is int and value >= 0}
            if size is not None:
                usage["context_tokens"] = size
        events = result.get("events", [])
        tool_seen = isinstance(events, list) and any(isinstance(event, dict) and event.get("type") == "tool_observed"
                                                   for event in events)
        native = job.get("mode") == "native_project"
        observation = result.get("native_execution") or {}
        if native and (observation.get("cleanup_confirmed") is not True
                       or observation.get("permission") != self._native_permission(job)):
            self.store.finish_job(job["id"], session_id=identity, error="native_cleanup_unconfirmed", uncertain=True)
            return
        if result.get("status") != "completed" or tool_seen and not native:
            code = "unexpected_tool_event" if tool_seen and not native else result.get("failure_code")
            if native and code == "subscription_limit_reached" and observation.get("side_effects_possible"):
                code = "native_side_effects_unconfirmed"
            code = code if isinstance(code, str) and code in _FAILURES else "provider_failed"
            if not text and isinstance(result.get("provider_said"), str):
                # What the partner's provider said when it refused ("your
                # subscription does not have access"): shown as the partner's
                # own message, as it would be in the partner's terminal.
                text = _visible(result["provider_said"])[:1000]
            # The session was confirmed above; outside a native project the
            # failure leaves the outcome open, not who the partner is.
            handoff = native and self._failure_handoff(job, result, code)
            self.store.finish_job(job["id"], session_id=identity, message=text, usage=usage,
                                  error=code, uncertain=True, handoff=handoff,
                                  confine=native and (handoff or self._failure_confined(job, result, code)),
                                  **({"identity_uncertain": False} if job.get("team") and not native else {}))
            return
        parsed = None
        try:
            parsed = _response(result.get("text", ""), partner_of(job["provider"]), self.store.partner_ids(job["room_id"]),
                               project=job.get("mode") in PROJECT_MODES, team=bool(job.get("team")),
                               folder=job.get("mode") == "project_folder", native=native,
                               native_phase=(job.get("team") or {}).get("job_phase"),
                               can_propose=partner_of(job["provider"]) == (job.get("team") or {}).get("plan_author"),
                               stable_native=self._uses_stable_native_schema(job))
            # Enforce the user's chosen boundary before even expanding an edit
            # or dispatching an inspection; provider prose is not authorization.
            if read_only(job.get("work_mode"), job.get("runtime_settings")) and (parsed.get("files") or parsed.get("edits")):
                # In a team the partner corrects its reply; a plain chat shows the refusal.
                raise RoomError("team_files_forbidden" if job.get("team") else
                                "plan_read_only" if job.get("work_mode") == "plan" else "permission_read_only")
            if native:
                if job.get("partner_handoff_inspection"):
                    self._finish_partner_handoff_inspection(job, parsed, identity, usage, observation)
                    return
                if job.get("native_partial_inspection"):
                    self._finish_native_partial_inspection(job, parsed, identity, usage, observation)
                    return
                if job.get("native_readonly_discussion"):
                    self._finish_native_readonly_discussion(job, parsed, identity, usage, observation)
                    return
                self._collect_native_changes(job, parsed)
                if job["team"]["job_phase"] == "review" and any(command["type"] == "review" for command in parsed["commands"]):
                    task = next(item for item in self.store.snapshot(job["room_id"])["team"]["tasks"] if item["id"] == job["team"]["task_id"])
                    actual = {entry["path"]: entry["sha256"] for entry in job["native_binding"]["files"]}
                    if (task["owner"] == job["provider"] and task.get("review_kind") != "self_check"
                            or job["native_binding"]["revision"] != task["result_revision"]
                            or job["native_binding"]["digest"] != task["result_digest"]
                            or any(actual.get(entry["path"]) != entry["sha256"] for entry in task["result_files"] or [])):
                        raise RoomError("native_review_unobserved")
            if parsed.get("project_request") is not None:
                if (job.get("team") or {}).get("job_phase") in {"checkpoint", "checkpoint_review"}:
                    raise RoomError("team_files_forbidden")
                self._finish_inspection(job, parsed, identity, usage)
                return
            if parsed.get("edits"):
                if (job.get("team") and job["team"]["job_phase"] != "work"
                        or not job.get("team") and job["kind"] in {"review", "help"}):
                    raise RoomError("team_files_forbidden")
                if (parsed["base_revision"] != job.get("artifact_base_revision")
                        or job.get("artifact_inspected_revision") != parsed["base_revision"]):
                    raise RoomError("project_revision_conflict")
                project = self._project(job["room_id"])
                base = ({"files": project.files_for_paths(list(dict.fromkeys(edit.get("path") for edit in parsed["edits"]
                                                       if isinstance(edit, dict))), revision=parsed["base_revision"])}
                        if job["mode"] == "project_folder" else project.snapshot(revision=parsed["base_revision"]))
                parsed["files"] = expand_edits(base, parsed["edits"])
            if job.get("team") and not native:
                self._extend_to_reply_files(job, parsed)
            if job.get("team") and not self._validate_team_result(job, parsed):
                self.store.finish_job(job["id"], session_id=identity, usage=usage,
                                      error="team_room_stopped")
                return
            if job.get("mode") == "project_folder":
                missing = self._missing_review_read(job, parsed)
                if missing is not None:
                    # A model's assertion is not evidence that it saw a result.
                    # Discard that premature verdict/message and provide a host
                    # observation, then resume the same bounded review phase.
                    self._finish_inspection(job, {"base_revision": job["artifact_base_revision"], "message": "",
                        "project_request": {"kind": "read", "path": missing, "query": None,
                                            "offset": 0, "limit": 200}}, identity, usage,
                                            purpose="required_review_inspection")
                    return
        except (RoomError, ProjectEditError, ProjectWorkspaceError, native_workspace.NativeWorkspaceError, UnicodeError) as error:
            code = error.code if hasattr(error, "code") else "invalid_agent_response"
            rejection_evidence = None
            if native and code in FORMAT_ERRORS:
                state = self.store.native_workspace(job["room_id"], job["provider"])
                task = next((item for item in self.store.snapshot(job["room_id"])["team"]["tasks"]
                             if item["id"] == job["team"]["task_id"]), None)
                paths = (task["write_paths"] if task and job["team"]["job_phase"] == "work"
                         and not read_only(job.get("work_mode"), job.get("runtime_settings")) else [])
                # Files the reply itself named in an extend are accounted for, even
                # when the extension was refused: the correction says to restore them.
                if task:
                    paths = _with_extension(paths, self._extension_paths(job, parsed))
                changes = self._audited_native_changes(job, state, paths, [])
                # What was already changed when the call began, with the same bytes
                # now, is not its doing (_collect_native_changes leaves it alone too).
                # Counted against it, the files an earlier call left behind when a
                # stop cut it off turned every later malformed reply of that partner
                # into a stop of the whole room, which cut off more calls in turn.
                leftover = self._unchanged_leftover(job, state)
                # A work call's own new files outside its paths are what its well-formed reply
                # would have published with it (_grant_free_paths). Real calls wrote notes and
                # helper scripts beside their task (11 files in one, 4 in another) and then named
                # a task wrongly: the whole room stopped though nothing about these files was
                # unknown. They are held to the correction like an earlier call's files: it finds
                # them byte for byte, and its corrected result publishes them (a help call's go to its
                # helper's own task, _help_files). A call that may not publish a file outside its
                # paths at all still stops the room.
                own = set()
                if (task and job["team"]["job_phase"] in {"work", "help"} and not task.get("repair_execution_id")
                        and not read_only(job.get("work_mode"), job.get("runtime_settings"))):
                    own = {item["path"] for item in changes["blocked"] if item["reason"] == "native_path_not_owned"}
                if any(item["path"] not in leftover and item["path"] not in own for item in changes["blocked"]):
                    self.store.finish_job(job["id"], session_id=identity, usage=usage,
                                          error="native_side_effects_unconfirmed", uncertain=True)
                    return
                if job.get("native_submission_rejection") is None:
                    job["native_submission_rejection"] = self._native_metadata_observation(state, changes, paths, [])
                    if changes["blocked"]:
                        # The corrected call finds them as they are, byte for byte (_unexpected_outside).
                        job["native_submission_rejection"]["found_outside_task"] = {
                            item["path"]: self._private_digest(state, item["path"]) for item in changes["blocked"]}
                rejection_evidence = {"binding": job.get("native_binding"),
                    "response_validation": (getattr(error, "diagnostic", None) or
                        (_command_shape_diagnostic(parsed["commands"]) if parsed and code == "invalid_team_commands" else None)),
                    "private_files": [{"path": entry["path"], "sha256": entry["sha256"]} for entry in changes["files"]],
                    "retained_files": changes.get("retained_files", [])}
            self.store.finish_job(job["id"], session_id=identity, message=text, usage=usage, error=code,
                                  correct_format=bool(job.get("team")) and not job.get("native_partial_inspection"),
                                  native_rejection=job.get("native_submission_rejection"), rejection_evidence=rejection_evidence,
                                  contained=native and code not in FORMAT_ERRORS and self._rejection_contained(job, parsed))
            return
        artifact_revision = artifact_digest = artifact_files = None
        if job.get("mode") in PROJECT_MODES:
            try:
                if parsed["base_revision"] != job.get("artifact_base_revision"):
                    raise RoomError("project_revision_conflict")
                if job.get("team") and not native and parsed["files"]:
                    self._merge_newer_reply(job, parsed)
                if not self.store.accept_artifact_result(job["id"], identity,
                    base_revision=parsed["base_revision"], has_files=bool(parsed["files"])):
                    return
                artifact_revision = job["artifact_inspected_revision"]
                if parsed["files"]:
                    if job["mode"] == "project_folder" and not job.get("team") and job["kind"] in {"review", "help"}:
                        raise RoomError("team_files_forbidden")
                    if job["artifact_inspected_revision"] != parsed["base_revision"]:
                        raise RoomError("project_revision_conflict")
                    # A native partner already wrote these bytes into its copy
                    # of the user's project; refusing them here would only
                    # fail its task. Text proposed in a reply is still checked.
                    if not native and any(_SECRET.search(str(item.get("content", ""))) for item in parsed["files"] if isinstance(item, dict)):
                        raise RoomError("artifact_sensitive_content")
                    # A reply merged onto a newer revision lands on that one (_merge_newer_reply).
                    project = self._project(job["room_id"])
                    try:
                        # Only the new revision is read from what apply returns.
                        committed = project.apply(job["provider"], job["id"],
                            job.get("reply_apply_revision", parsed["base_revision"]), parsed["files"],
                            **({"allow_disjoint": True, "ownership_grants": {**self.store.ownership_grant(job["id"]),
                                                                              **job.get("reply_merge_grants", {})}}
                               if job.get("team") else {}),
                            **({"native": True} if native else {}),
                            **({"content": False} if isinstance(project, FolderWorkspace) else {}))
                    except ProjectWorkspaceError as error:
                        if not self._publish_refusal_handed_back(job, parsed, error):
                            raise
                        committed = None
                    if committed is not None:
                        artifact_revision = committed["revision"]
                if native:
                    state = self.store.native_workspace(job["room_id"], job["provider"])
                    state = native_workspace.acknowledge_published(state["project"], state,
                        job.get("native_published_candidates", []), resolved_paths=parsed["resolved_conflicts"])
                    self.store.save_native_workspace(job["room_id"], job["provider"], state)
                if job.get("team"):
                    actual, artifact_digest = project_state(self._project(job["room_id"]), artifact_revision)
                    task = next((item for item in self.store.snapshot(job["room_id"])["team"]["tasks"]
                                 if item["id"] == job["team"]["task_id"]), None)
                    # The task's paths include those its extend adds in finish_job below.
                    paths = set(_with_extension(task["write_paths"], self._extension_paths(job, parsed))) if task else set()
                    # Folder snapshots list the files actually changed so far.
                    # A work message or help request may precede creation of a
                    # declared output; reading every write_path would reject it.
                    # Complete commands still validate all required paths above.
                    actual_files = (self._project(job["room_id"]).metadata_for_paths(sorted(paths), revision=artifact_revision)
                                    if native else actual["files"])
                    artifact_files = [{"path": file["path"], "sha256": file["sha256"]}
                                      for file in actual_files if file["path"] in paths]
                    if native:
                        # A captured file this task removed is part of its
                        # result: no bytes, like a wanted None in delivery.
                        present = {file["path"] for file in artifact_files}
                        artifact_files += [{"path": file["path"], "sha256": None} for file in actual.get("deleted_files", [])
                                           if file["path"] in paths and file["path"] not in present]
                        artifact_files.sort(key=lambda file: file["path"])
                else:
                    actual = project_metadata(self._project(job["room_id"]), artifact_revision)
                    artifact_files = [{"path": file["path"], "sha256": file["sha256"]} for file in actual["files"]]
            except (RoomError, ProjectWorkspaceError, native_workspace.NativeWorkspaceError) as error:
                self.store.finish_job(job["id"], session_id=identity, usage=usage,
                    message=parsed["message"], error=error.code,
                    uncertain=error.code in {"project_commit_unconfirmed", "session_identity_changed"})
                return
        if job.get("team") and artifact_digest is None:
            completed = next((command for command in parsed["commands"] if command["type"] == "complete"), None)
            if completed:
                artifact_digest = hashlib.sha256(completed["result"].encode("utf-8")).hexdigest()
                artifact_files = []
        try:
            repair = next((command for command in parsed.get("commands", [])
                           if command["type"] == "request_help" and command.get("repair_paths")), None)
            native_repair = self._native_repair_metadata(job, repair["repair_paths"]) if repair else None
            self.store.finish_job(job["id"], session_id=identity, usage=usage,
                                  message=parsed["message"], state=parsed["state"], action=parsed["action"],
                                  artifact_revision=artifact_revision,
                                  **({"team_commands": parsed["commands"], "artifact_digest": artifact_digest,
                                      "artifact_files": artifact_files, "native_repair": native_repair,
                                      "merge_conflicts": job.get("native_merge_conflicts"),
                                      "help_files": job.get("native_help_files")}
                                     if job.get("team") else {"artifact_files": artifact_files}))
        except RoomError:
            if artifact_revision is not None and parsed.get("files"):
                # The immutable version may be committed although room metadata
                # failed. Keep an explicit unknown outcome; never regenerate it.
                self._background_error = "project_commit_unconfirmed"
                self.store.finish_job(job["id"], session_id=identity,
                    error="project_commit_unconfirmed", uncertain=True)
            else:
                raise

    def _missing_review_read(self, job, parsed):
        binding = job.get("team") or {}
        team_review = binding.get("job_phase") == "review" and any(
            command.get("type") == "review" and command.get("verdict") == "accept"
            for command in parsed.get("commands", []))
        if not team_review and not (not binding and job["kind"] == "review"):
            return None
        revision = job["artifact_inspected_revision"]
        snapshot = self.store.snapshot(job["room_id"])
        if team_review:
            task = next(item for item in snapshot["team"]["tasks"] if item["id"] == binding["task_id"])
            expected = task.get("result_files") or []
        else:
            pending = next((event for event in snapshot["events"] if event["kind"] == "artifact_pending"
                            and event.get("job_id") == job["parent_id"]), None)
            if pending is None:
                return None
            project = self._project(job["room_id"])
            before = {file["path"]: file["sha256"] for file in project_metadata(project, pending["base_revision"])["files"]}
            expected = [file for file in project_metadata(project, revision)["files"]
                        if before.get(file["path"]) != file["sha256"]]
        reads = self.store.inspection_reads(job["room_id"], job["provider"], binding.get("run_id"),
                                             binding.get("task_id"), binding.get("job_phase", job["kind"]))
        # An empty file has no nonempty fragment; offset zero at that exact
        # revision still records a real read. Other empty out-of-range reads do
        # not count as inspection.
        paths = [file["path"] for file in expected]
        files = [file for offset in range(0, len(paths), 16)
                 for file in self._project(job["room_id"]).files_for_paths(paths[offset:offset + 16], revision=revision)]
        sizes = {file["path"]: file["bytes"] for file in files}
        for file in expected:
            seen = any(read["path"] == file["path"] and read["sha256"] == file["sha256"]
                       and read["revision"] == revision
                       and (read["content_bytes"] > 0 or sizes.get(file["path"]) == 0 and read["offset"] == 0)
                       for read in reads)
            if not seen:
                return file["path"]
        return None

    def _finish_inspection(self, job, parsed, identity, usage, *, purpose=None):
        if parsed["base_revision"] != job.get("artifact_base_revision"):
            raise RoomError("project_revision_conflict")
        if not self.store.accept_artifact_result(job["id"], identity,
                base_revision=parsed["base_revision"], has_files=False):
            return
        revision = job["artifact_inspected_revision"]
        try:
            result = self._project(job["room_id"]).inspect(parsed["project_request"], revision=revision)
        except ProjectWorkspaceError as error:
            # An unavailable/binary/ignored file is a normal browsing result.
            # Corrupt storage or an unknown revision must stop rather than hide
            # missing evidence inside an apparent successful observation.
            if error.code not in {"invalid_project_files", "invalid_project_request", "project_file_unavailable",
                                  "project_binary_file", "project_sensitive_content", "project_search_limit_exceeded",
                                  "project_read_limit_exceeded", "project_limit_exceeded"}:
                raise
            result = {"error": error.code, "revision": revision}
        observation = {"artifact_revision": revision, "request": parsed["project_request"], "result": result}
        if parsed["project_request"]["kind"] == "read" and "error" not in result:
            comparison = self._project(job["room_id"]).source_comparison(parsed["project_request"]["path"], revision=revision)
            result["source_comparison"] = comparison
            # Escaping quotes/newlines can grow a valid 16KiB text fragment.
            # Keep the actual read intact; shorten only the optional diff and
            # retain an explicit indication of the omitted comparison.
            while (isinstance(comparison.get("diff"), str) and comparison["diff"]
                   and len(json.dumps(observation, ensure_ascii=False).encode("utf-8")) > MAX_INSPECTION_CONTEXT_BYTES - 1024):
                comparison["diff"] = comparison["diff"][:len(comparison["diff"]) // 2]
                comparison["truncated"] = True
        if purpose:
            observation["purpose"] = purpose
        self.store.finish_project_inspection(job["id"], session_id=identity, message=parsed["message"], usage=usage,
                                             observation=observation)

    @staticmethod
    def _team_worker_cleanup_unknown(snapshot):
        confirmed = {event["job_id"] for event in snapshot["events"] if event["kind"] == "job_cleanup"
                     and event.get("cleanup_confirmed") is True}
        return any(job["status"] in {"unknown", "interrupted"}
                   and job["id"] not in confirmed
                   for job in snapshot["jobs"])

    @staticmethod
    def _team_cleanup_unknown(snapshot):
        """Only a durable never-started reservation can lack a cleanup receipt."""
        current = snapshot.get("current_run")
        if not current:
            return False
        queued = {event["run_id"] for event in snapshot["events"] if event["kind"] == "execution_queued"}
        started = {event["run_id"] for event in snapshot["events"] if event["kind"] == "execution_started"}
        for execution in snapshot["executions"]:
            if execution["team_run_id"] != current["id"]:
                continue
            if execution["result"] is not None:
                if execution["result"].get("cleanup_confirmed") is not True:
                    return True
            elif not (execution["id"] in queued and execution["id"] not in started
                      and execution["status"] in {"queued", "cancelled", "interrupted"}):
                return True
        return False

    async def _stop(self, room_id, *, code="cancel_requested", status="cancelled", outbox_request_id=None):
        previous = self.store.snapshot(room_id)
        if (previous["cancellation_confirmed"] is True and not self._team_cleanup_unknown(previous)
                and (not previous.get("team") or not self._team_worker_cleanup_unknown(previous))):
            return previous
        self.store.request_stop(room_id, code, excluding_request_id=outbox_request_id)
        capture = self._captures.get(room_id)
        if capture is not None:
            capture[1].set()
        tasks = [task for (room, _), task in self._workers.items() if room == room_id and not task.done()]
        execution = self._executions.get(room_id)
        if execution is not None and not execution.done():
            tasks.append(execution)
        handoff = self._quota_handoff_tasks.get(room_id)
        if handoff is not None and not handoff.done():
            tasks.append(handoff)
        for task in tasks:
            task.cancel()
        if capture is not None and not capture[0].done():
            tasks.append(capture[0])
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=14)
        else:
            pending = set()
        snapshot = self.store.snapshot(room_id)
        cleanup_unknown = any(item["status"] == "unknown" or
                              (item["result"] is not None and not item["result"]["cleanup_confirmed"])
                              for item in snapshot["executions"])
        if snapshot.get("current_run"):
            cleanup_unknown = self._team_cleanup_unknown(snapshot) or self._team_worker_cleanup_unknown(snapshot)
        self.store.finish_stop(room_id, confirmed=not pending and not cleanup_unknown, final_status=status)
        return self._snapshot(room_id)

    async def cancel_room(self, room_id):
        self._available()
        # Resolve/validate the canonical ID before comparing it with tracked worker keys.
        room_id = self.store.snapshot(room_id, events=False)["room"]["id"]
        self.store.note_outbox_stop(room_id)
        return await self._stop(room_id)

    async def expire_tasks(self):
        if self._closed:
            return
        self._resume_partner_operations()
        if self._resumable:
            self._resume_detached_calls()
        if self._abandoned_calls:
            self._sweep_abandoned_calls()
        for room in self.store.list_rooms()["rooms"]:
            # Every 2 s for every room, on the loop every request shares. A room
            # in the middle of a call is most of a working day, and nothing
            # below needs more of it than this: no handoff and no automatic
            # continue while a call runs, and late cleanup only looks at calls
            # that ended badly.
            watch = self.store.watch(room["id"])
            generation = self.store.write_generation
            active = watch["room"]["lifecycle_state"] == "active"
            if watch["busy"] and not self._quota_wait_applies(watch):
                snapshot = None
            else:
                # None of these steps reads the timeline, and copying a long
                # room's (139k events) each time kept the app busy and its
                # memory high.
                snapshot = self.store.snapshot(room["id"], events=False)
                generation = self.store.write_generation
                # Archived and removed rooms never hand over, wait for quota or
                # continue by themselves; those steps return early for them, but
                # only after reading the room again. Late cleanup still applies.
                if active:
                    # Each step used to read the room again, three reads a room
                    # every 2 s. While nothing has been written since this one,
                    # it is still the room.
                    self._schedule_quota_handoff(
                        room["id"], snapshot if self.store.write_generation == generation else None)
                    self._schedule_quota_wait(room["id"], snapshot)
                    self._look_for_reviewer(room["id"], snapshot)
            self._confirm_late_cleanup(room["id"], snapshot or watch)
            if active:
                # However the room got going again (a button, another client).
                self.store.deliver_held_messages(room["id"])
            self._settle_clean_stop(room["id"])
            if not active or (snapshot is None and self.store.write_generation == generation):
                self._auto_continues.pop(room["id"], None)
            else:
                self._schedule_auto_continue(
                    room["id"], snapshot if snapshot is not None and self.store.write_generation == generation
                    else self.store.snapshot(room["id"], events=False))
            objective = watch["objective"]
            deadline = objective["deadline"] if objective else watch["budget"]["deadline"]
            if room["status"] == "running" and deadline_reached(deadline, self.clock()):
                code = "objective_deadline_exceeded" if objective else "deadline_exceeded"
                await self._stop(room["id"], code=code, status="budget_exhausted")

    async def shutdown(self):
        if self._closed:
            return
        self._closed = True
        with self._display_turns:   # refreshes waiting for a turn end without computing
            self._display_turns.notify_all()
        # A display read still computing on a thread is not waited for: whoever
        # waits for it is answered now, and what it finds is never kept.
        for flight in self._display_flights.values():
            if not flight.future.done():
                flight.future.set_exception(RoomError("service_stopping"))
                flight.future.exception()
        self._display_flights.clear()
        if self.partner_manager is not None:
            if self._limit_probe is not None and not self._limit_probe.done():
                self._limit_probe.cancel()
                await asyncio.gather(self._limit_probe, return_exceptions=True)
            await self.partner_manager.native_login.close()
            await self.partner_manager.native_install.close()
        partner_tasks = [task for task in self._partner_tasks.values() if not task.done()]
        for task in partner_tasks:
            task.cancel()
        await asyncio.gather(*partner_tasks, return_exceptions=True)
        try:
            # Calls that can run on without this service are left running for
            # the next one (an upgrade, the app quitting); the rest are stopped.
            detached = await self._detach_native_calls()
            room_ids = {room_id for (room_id, _), task in self._workers.items() if not task.done()}
            room_ids.update(room_id for room_id, task in self._executions.items() if not task.done())
            room_ids.update(room_id for room_id, (task, _) in self._captures.items() if not task.done())
            room_ids.update(room_id for room_id, task in self._quota_handoff_tasks.items() if not task.done())
            await asyncio.gather(*(self._stop(room_id, code="service_shutdown", status="interrupted")
                                   for room_id in room_ids - detached))
        finally:
            pending = [task for task in self._workers.values() if not task.done()]
            pending.extend(task for task in self._executions.values() if not task.done())
            pending.extend(task for task, _ in self._captures.values() if not task.done())
            pending.extend(task for task in self._lifecycle_tasks.values() if not task.done())
            try:
                receipts_known = all(
                    snapshot.get("cancellation_confirmed") is not False
                    and all(item["status"] not in {"queued", "working", "unknown"}
                            and item.get("result") is not None
                            and item["result"].get("cleanup_confirmed") is True
                            for item in snapshot["executions"])
                    for snapshot in (self.store.snapshot(room["id"])
                                     for room in self.store.list_rooms()["rooms"]))
            except (RoomError, KeyError, IndexError, TypeError, ValueError):
                # An unreadable/legacy receipt cannot confirm cleanup, but it
                # must not prevent releasing a service with no live children.
                receipts_known = False
            self.shutdown_cleanup_confirmed = not pending and receipts_known
            if pending:
                # Keep the exclusive lock until tracked child cleanup actually finishes.
                async def release_when_stopped():
                    await asyncio.gather(*pending, return_exceptions=True)
                    self.store.close()
                self._cleanup_task = asyncio.create_task(release_when_stopped())
                raise RoomError("cleanup_unconfirmed")
            else:
                self.store.close()

