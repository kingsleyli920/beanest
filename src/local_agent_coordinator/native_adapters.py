"""Subscription CLI turns with explicitly selected native tool permissions.

Full access is genuinely unsandboxed. ``cwd`` selects a working directory, not a
security boundary; callers must arrange private workspaces and file ownership.
Tool receipts report observed execution, never infer tests from assistant prose.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import signal
import shlex
import shutil
import stat
import sys
import re
import subprocess
import tempfile
import threading
import time
import uuid

from . import adapters, job_progress, session_context
from .reply_language import language_rule

_PERMISSIONS = {'plan', 'read_only', 'workspace_write', 'full_access'}
_CODEX_TOOLS = {'command_execution', 'file_change', 'mcp_tool_call', 'web_search',
                'todo_list', 'plan', 'context_compaction', 'image_generation',
                'tool_call', 'function_call', 'collab_tool_call'}
def _claude_tool_name_valid(name):
    """Validate wire names; native permissions decide which tools may execute."""
    return (isinstance(name, str)
            and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.:-]{0,255}', name) is not None)


_CLEANUP_SETTLE_SECONDS = 10
# A command a partner runs is ended when none of its own processes has run at
# all for STUCK_TOOL_IDLE_SECONDS: every one of them is blocked on something that
# will not come (a named pipe nobody writes, a prompt, a promise a page never
# settles). The partner itself keeps running and gets the command's failure back.
# A command that wakes now and then is left alone however little CPU it uses: it
# may be reading the output of work it handed to an app outside its tree, or
# waiting on a lock another program holds. Its own processes are those in the
# process group it was started in. What it started in a group of its own (a
# headless browser, a server) wakes on its own timers whether or not the command
# is getting anywhere, so its waking is not the command's progress; only real
# work there is, STUCK_TOOL_HELPER_CPU_SECONDS of CPU within the window. Where
# the system will not say whether a process ran, own processes that gained less
# than STUCK_TOOL_CPU_SECONDS count as idle. Module level so tests can shorten them.
STUCK_TOOL_IDLE_SECONDS = 1800
STUCK_TOOL_CPU_SECONDS = 2.0
# 5% of one core over the window. An idle headless Chrome that a hung check
# script waited on used 1-8 CPU-seconds per 30 minutes (measured 2026-12-31); a
# page still rendering uses a whole core.
STUCK_TOOL_HELPER_CPU_SECONDS = 90.0
STUCK_TOOL_POLL_SECONDS = 30
# Children a CLI starts in its first seconds are its own servers (MCP), not commands.
_TOOL_START_GRACE_SECONDS = 5
_PUBLIC_PROGRESS_CACHE_SIZE = 256
_MAX_PUBLIC_PROGRESS_BYTES = 16 * 1024
ACTIVITY_OPERATIONS = frozenset({
    'read_file', 'edit_file', 'write_file', 'search_files', 'run_command',
    'search_web', 'fetch_web', 'update_plan', 'delegate', 'generate_image', 'use_tool',
})
ACTIVITY_EXECUTABLES = frozenset({'rg', 'git', 'python', 'python3', 'godot', 'node', 'npm', 'npx', 'pytest'})
_TOOL_OPERATIONS = {
    'Read': 'read_file', 'Edit': 'edit_file', 'MultiEdit': 'edit_file',
    'NotebookEdit': 'edit_file', 'Write': 'write_file', 'file_change': 'edit_file',
    'Glob': 'search_files', 'Grep': 'search_files',
    'Bash': 'run_command', 'PowerShell': 'run_command', 'command_execution': 'run_command',
    'WebSearch': 'search_web', 'web_search': 'search_web', 'WebFetch': 'fetch_web',
    'TodoWrite': 'update_plan', 'todo_list': 'update_plan', 'plan': 'update_plan',
    'TaskCreate': 'update_plan', 'TaskUpdate': 'update_plan',
    'Task': 'delegate', 'Agent': 'delegate', 'collab_tool_call': 'delegate',
    'image_generation': 'generate_image',
}


def _activity_summary(tool, value):
    """Return labels from finite vocabularies, never native argument content.

    An executable label describes only a requested command's leading program.
    It does not establish purpose, successful execution, or a passed test.
    Paths and file names are deliberately excluded, including relative names.
    """
    operation = _TOOL_OPERATIONS.get(tool, 'use_tool')
    summary = {'operation': operation}
    command = value.get('command') if isinstance(value, dict) else None
    if operation != 'run_command' or not isinstance(command, str) or len(command) > 8192:
        return summary
    try:
        words = shlex.split(command)
        # Codex commonly reports its shell wrapper. Unwrap only this exact
        # simple shape; never interpret shell code or inspect its output.
        if (len(words) == 3 and words[0].rsplit('/', 1)[-1] in {'sh', 'bash', 'zsh'}
                and words[1] in {'-c', '-lc'}):
            command = words[2]
            words = shlex.split(command)
    except ValueError:
        return summary
    if (not words or any(character in command for character in '\n\r\x00`$|;&<>')
            or '\\' in words[0]):
        return summary
    executable = words[0].rsplit('/', 1)[-1]
    if executable in ACTIVITY_EXECUTABLES:
        summary['executable'] = executable
    return summary


def _structured_final_text(text):
    """Recognize complete coordinator envelopes, not JSON as a content type."""
    candidate = text.strip()
    fenced = re.fullmatch(r'```(?:json)?\s*\n(.*?)\n```', candidate, re.DOTALL)
    if fenced is not None:
        candidate = fenced[1]
    try:
        value = adapters._strict_json(candidate)
    except (ValueError, UnicodeError, RecursionError):
        return False
    if not isinstance(value, dict) or not isinstance(value.get('message'), str):
        return False
    # Older simple turns use this closed response shape. Team turns use the
    # versioned file envelope. Neither rule suppresses ordinary JSON examples,
    # arrays, partial snippets or code blocks merely for being structured text.
    if set(value) == {'message', 'action'} and value['action'] == 'finish':
        return True
    required = {'message', 'state', 'commands', 'base_revision', 'files', 'edits',
                'unchanged_paths', 'resolved_conflicts'}
    return (set(value) == required and isinstance(value['state'], str)
            and type(value['base_revision']) is int
            and all(isinstance(value[key], list) for key in
                    ('commands', 'files', 'edits', 'unchanged_paths', 'resolved_conflicts'))
            and all(isinstance(command, dict) and isinstance(command.get('type'), str)
                    for command in value['commands']))
# How long a partner's command may run is the partner's call: the ceiling is
# Claude Code 2.1.316's finite supplier maximum, and the Bash tool tells the
# model it may pass any timeout up to it. A command the model gave no timeout
# ends after an hour instead of Claude Code's two minutes, and the model gets
# "Command timed out" back and decides what to do next. Without that default a
# check script that hung on a page held the 九烛 room's call for 26 hours
# (2026-12-30). The host's explicit task deadline and cancellation remain independent.
_CLAUDE_BASH_DEFAULT_TIMEOUT_MS = str(60 * 60 * 1000)
_CLAUDE_BASH_MAX_TIMEOUT_MS = '2147483647'
# A background command or monitor wakes the model later in a new turn of the
# same process, so one native call would end with several result events and be
# rejected as incomplete. Long checks run in the foreground instead.
_CLAUDE_BASH_ENV = {
    'BASH_DEFAULT_TIMEOUT_MS': _CLAUDE_BASH_DEFAULT_TIMEOUT_MS,
    'BASH_MAX_TIMEOUT_MS': _CLAUDE_BASH_MAX_TIMEOUT_MS,
    'CLAUDE_CODE_DISABLE_BACKGROUND_TASKS': '1',
}
_CLAUDE_WAKEUP_TOOLS = 'Monitor,CronCreate,CronDelete,CronList,ScheduleWakeup'


def _inbox_hook_command():
    """The command line of inbox_hook, the same for Claude Code and Codex."""
    return shlex.join([sys.executable, '-I', str(Path(__file__).with_name('inbox_hook.py'))])


_INBOX_HOOK_TIMEOUT = 5
# Codex's key for the first PostToolUse hook given on its own command line: the
# -c layer's synthetic source path, the event, the group and handler index
# (config_toml_source_path in codex-rs/hooks/src/engine/discovery.rs and hook_key
# in codex-rs/hooks/src/lib.rs, rust-v0.144.4; `codex app-server` hooks/list
# reports this key for such a hook).
_CODEX_FLAG_HOOK_KEY = '/<session-flags>/config.toml:post_tool_use:0:0'


def _toml_string(text):
    """A TOML basic string for any text: quotes, backslashes and control characters escaped."""
    return '"' + ''.join('\\' + character if character in '"\\' else
                         '\\u%04x' % ord(character) if ord(character) < 0x20 or ord(character) == 0x7f else character
                         for character in text) + '"'


def _codex_hook_trust(command, timeout):
    """The hash Codex compares before it runs a PostToolUse command hook with matcher '*'.

    Computed as Codex computes it (command_hook_hash in
    codex-rs/hooks/src/engine/discovery.rs, version_for_toml in
    codex-rs/config/src/fingerprint.rs, rust-v0.144.4): the hook's normalized
    group as JSON with sorted keys and no spaces, then SHA-256.
    """
    identity = {'event_name': 'post_tool_use', 'matcher': '*',
                'hooks': [{'type': 'command', 'command': command, 'timeout': timeout, 'async': False}]}
    canonical = json.dumps(identity, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return 'sha256:' + hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _codex_inbox_hook_flags():
    """-c flags that give one Codex call the inbox hook, trusted for that call only.

    Codex runs a hook no administrator manages only once its exact definition
    is trusted, and reads that trust from two places: the user's config.toml
    and the call's own -c flags (hook_states_from_stack in
    codex-rs/hooks/src/config_rules.rs, rust-v0.144.4). So the hook and its
    trust both travel on this command line. Nothing is written to the user's
    config, and the trust names this one hook by key and by the hash of its
    definition, so no hook of the user's gains anything; the user's own hooks
    keep running as they would. --dangerously-bypass-hook-trust would instead
    run every enabled hook the user never trusted.
    """
    command = _inbox_hook_command()
    hook = '[{matcher="*",hooks=[{type="command",command=%s,timeout=%d}]}]' % (_toml_string(command), _INBOX_HOOK_TIMEOUT)
    state = '{%s={trusted_hash=%s}}' % (_toml_string(_CODEX_FLAG_HOOK_KEY),
                                        _toml_string(_codex_hook_trust(command, _INBOX_HOOK_TIMEOUT)))
    return ['-c', 'hooks.PostToolUse=' + hook, '-c', 'hooks.state=' + state]


def _claude_settings(rule=None):
    """Settings for a Beanest-owned Claude Code turn.

    The hook runs after every tool call and hands over what reached the call's
    inbox since it last looked (see inbox_hook). It prints nothing when there is
    nothing new, and a failure or its five-second limit never stops the tool call.
    Two more hooks keep the language rule across a compaction (see compact_hook).
    """
    hooks = {'PostToolUse': [{'matcher': '*', 'hooks': [{'type': 'command', 'command': _inbox_hook_command(),
                                                         'timeout': _INBOX_HOOK_TIMEOUT}]}]}
    if rule:
        script = str(Path(__file__).with_name('compact_hook.py'))
        for event, matcher in (('PreCompact', '*'), ('SessionStart', 'compact')):
            again = shlex.join([sys.executable, '-I', script, event, rule])
            hooks[event] = [{'matcher': matcher, 'hooks': [{'type': 'command', 'command': again, 'timeout': 5}]}]
    return json.dumps({'apiKeyHelper': '', 'env': _CLAUDE_BASH_ENV, 'hooks': hooks}, separators=(',', ':'))


def _nonnegative_number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _claude_metadata_valid(event):
    """Validate known non-execution notices without retaining their content."""
    subtype = event.get('subtype')
    if subtype == 'vcs_state_changed':
        # Native schema calls this a repository-cache hint, never a completed
        # tool or proof of a commit/merge. Future kind strings are supported.
        if (not all(isinstance(event.get(key), str) for key in ('kind', 'cwd', 'session_id'))
                or 'branch' in event and not isinstance(event['branch'], str)):
            return False
        try:
            uuid.UUID(event['uuid'])
        except (KeyError, ValueError, TypeError, AttributeError):
            return False
        return True
    if subtype == 'ui_invalidate':
        # Installed Claude Code 2.1.316's internal SDK notice asks remote
        # surfaces to redraw ui.render. It is neither a tool nor permission.
        required = {'type', 'subtype', 'event', 'uuid', 'session_id'}
        if (not required <= set(event) or set(event) - required - {'prompts_screened', 'instances'}
                or event['event'] != 'ui.render' or not isinstance(event['session_id'], str)
                or 'prompts_screened' in event and event['prompts_screened'] is not True):
            return False
        try:
            uuid.UUID(event['uuid'])
        except (ValueError, TypeError, AttributeError):
            return False
        if 'instances' in event:
            fields = {'surface', 'component', 'instance_id'}
            if not isinstance(event['instances'], list) or any(
                not isinstance(item, dict) or set(item) != fields
                or not all(isinstance(item[key], str) for key in fields)
                for item in event['instances']):
                return False
        return True
    if subtype == 'background_tasks_changed':
        # This is the SDK's complete live-task inventory, not a tool result or
        # a test outcome. The CLI still owns task execution and notifications.
        fields = {'type', 'subtype', 'tasks', 'uuid', 'session_id'}
        if (set(event) != fields or not isinstance(event['tasks'], list)
                or not isinstance(event['session_id'], str)):
            return False
        try:
            uuid.UUID(event['uuid'])
        except (ValueError, TypeError, AttributeError):
            return False
        required = {'task_id', 'task_type', 'description'}
        optional_text = {'run_id', 'subagent_type', 'parent_task_id'}
        optional_bool = {'ambient', 'awaited'}  # awaited is in installed 2.1.316.
        for task in event['tasks']:
            if (not isinstance(task, dict) or not required <= set(task)
                    or set(task) - required - optional_text - optional_bool
                    or not all(isinstance(task[key], str) for key in required)
                    or any(not isinstance(task[key], str) for key in optional_text & set(task))
                    or any(type(task[key]) is not bool for key in optional_bool & set(task))):
                return False
        return True
    if subtype == 'informational':
        return (isinstance(event.get('content'), str)
                and isinstance(event.get('level'), str)
                and event['level'] in {'info', 'notice', 'suggestion', 'warning'}
                and ('prevent_continuation' not in event or type(event['prevent_continuation']) is bool))
    if subtype == 'api_retry':
        return (all(_nonnegative_number(event[key]) for key in
                    ('attempt', 'max_retries', 'retry_delay_ms') if key in event)
                and (event.get('error_status') is None or type(event['error_status']) is int)
                and ('error_category' not in event or isinstance(event['error_category'], str)))
    if subtype == 'thinking_tokens':
        return all(_nonnegative_number(event.get(key)) for key in
                   ('estimated_tokens', 'estimated_tokens_delta'))
    if subtype == 'files_persisted':
        return (isinstance(event.get('files'), list) and isinstance(event.get('failed'), list)
                and isinstance(event.get('processed_at'), str))
    if subtype == 'task_updated':
        patch = event.get('patch')
        return (isinstance(event.get('task_id'), str) and isinstance(patch, dict)
                and ('status' not in patch or isinstance(patch['status'], str) and patch['status'] in
                     {'pending', 'running', 'completed', 'failed', 'killed'}))
    return None


_CLAUDE_STREAM_SYSTEM_SUBTYPES = frozenset({'init', 'permission_denied', 'compact_boundary', 'status',
                                            'task_started', 'task_progress', 'task_notification'})


def _claude_future_system_notice(event):
    """A new Claude Code system subtype is a notice, not execution or a result.

    Claude Code adds system notices between releases (``notification`` in
    2.1.319, ``ui_invalidate`` in 2.1.316). Tool execution only arrives as
    assistant tool_use / user tool_result blocks and the turn's outcome only as
    ``result``, so an unrecognized notice cannot carry authority. Rejecting it
    discarded completed turns and stopped every room after each CLI update.
    Known subtypes keep their strict shape checks.
    """
    subtype = event.get('subtype')
    return (event.get('type') == 'system' and isinstance(subtype, str)
            and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', subtype) is not None
            and subtype not in _CLAUDE_STREAM_SYSTEM_SUBTYPES
            and _claude_metadata_valid(event) is None)


def _claude_permission_denied_valid(event):
    """Official top-level advisory only; it never completes a tool call."""
    required = {'type', 'subtype', 'tool_name', 'tool_use_id', 'message', 'uuid', 'session_id'}
    optional = {'decision_reason_type', 'decision_reason_code', 'decision_reason'}
    if (not required <= set(event) or set(event) - required - optional
            or event['type'] != 'system' or event['subtype'] != 'permission_denied'
            or not isinstance(event['tool_name'], str)
            or not _claude_tool_name_valid(event['tool_name']) or event['tool_name'] == 'StructuredOutput'
            or not isinstance(event['tool_use_id'], str)
            or re.fullmatch(r'[A-Za-z0-9_.:-]{1,256}', event['tool_use_id']) is None
            or not isinstance(event['message'], str) or not isinstance(event['session_id'], str)
            or any(not isinstance(event[key], str) for key in optional if key in event)
            or 'decision_reason_code' in event and event['decision_reason_code'] not in {
                'outside_reads_blocked', 'memory_paused', 'classifier_transcript_too_long'}):
        return False
    try:
        return str(uuid.UUID(event['uuid'])) == event['uuid']
    except (ValueError, TypeError, AttributeError):
        return False


def _protocol_diagnostic(raw, ignored=()):
    """Record bounded protocol shape when rejected or skipped, never payload values.

    ``ignored`` names why the stream parser skipped this event while the call
    carried on; without it the event ended the call.
    """
    value = {'type': 'native_protocol_diagnostic'}
    if ignored:
        value['ignored'] = list(ignored)
    try:
        event = adapters._strict_json(raw)
    except (ValueError, UnicodeError, RecursionError):
        return value
    if isinstance(event, dict):
        for source, target in (('type', 'event_type'), ('subtype', 'event_subtype')):
            label = event.get(source)
            if isinstance(label, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', label):
                value[target] = label
        item = event.get('item')
        if (isinstance(item, dict) and isinstance(item.get('type'), str)
                and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', item['type'])):
            # A Codex item's kind is a protocol label like the event's own.
            value['item_type'] = item['type']
        if event.get('type') == 'assistant':
            message = event.get('message')
            content = message.get('content') if isinstance(message, dict) else None
            if isinstance(content, list):
                # Closed vocabulary: a block's own type string may be anything.
                value['block_count'] = len(content)
                value['block_types'] = [
                    'invalid' if not isinstance(block, dict) else block['type']
                    if isinstance(block.get('type'), str) and block['type'] in {
                        'text', 'thinking', 'redacted_thinking', 'tool_use'} else 'unknown'
                    for block in content[:8]]
        if event.get('type') == 'system' and event.get('subtype') == 'permission_denied':
            fields = {'type', 'subtype', 'tool_name', 'tool_use_id', 'message', 'uuid', 'session_id',
                      'agent_id', 'decision_reason_type', 'decision_reason_code', 'decision_reason'}
            value['event_fields'] = sorted(set(event) & fields)
            value['field_types'] = {key: type(event[key]).__name__ for key in sorted(set(event) & fields)}
            value['unknown_field_count'] = len(set(event) - fields)
        if event.get('type') == 'user':
            # Names are allowlisted too: arbitrary object keys may themselves
            # contain secrets. Only container types and known booleans survive.
            fields = {'type', 'message', 'parent_tool_use_id', 'session_id', 'uuid',
                      'timestamp', 'isSynthetic', 'isReplay'}
            value['event_fields'] = sorted(set(event) & fields)
            value['unknown_field_count'] = len(set(event) - fields)
            for key in ('isSynthetic', 'isReplay'):
                if type(event.get(key)) is bool:
                    value[key] = event[key]
            message = event.get('message')
            value['message_type'] = type(message).__name__
            if isinstance(message, dict):
                value['message_fields'] = sorted(set(message) & {'role', 'content'})
                value['message_unknown_field_count'] = len(set(message) - {'role', 'content'})
                content = message.get('content')
                value['content_type'] = type(content).__name__
                if isinstance(content, list):
                    value['block_count'] = len(content)
                    value['blocks'] = []
                    for block in content[:8]:
                        shape = {'container': type(block).__name__}
                        if isinstance(block, dict):
                            block_fields = {'type', 'text', 'tool_use_id', 'is_error', 'content'}
                            shape['fields'] = sorted(set(block) & block_fields)
                            shape['unknown_field_count'] = len(set(block) - block_fields)
                            if isinstance(block.get('type'), str) and block['type'] in {'text', 'tool_result'}:
                                shape['type'] = block['type']
                            elif isinstance(block.get('type'), str):
                                shape['type'] = 'unknown'
                        value['blocks'].append(shape)
    return value


def _claude_synthetic_user_text(event):
    """Recognize official synthetic context text, never tool execution.

    Claude Code 2.1.316 emits user-role compact summaries/context furniture.
    This closed shape does not authorize a tool result or become final text.
    The caller must additionally match its already established session.
    """
    required = {'type', 'message', 'parent_tool_use_id', 'session_id', 'isSynthetic'}
    if (not required <= set(event) or set(event) - required - {'uuid', 'timestamp', 'isReplay'}
            or event['type'] != 'user'
            or event['isSynthetic'] is not True or event['parent_tool_use_id'] is not None
            or not isinstance(event['session_id'], str)
            or 'isReplay' in event and type(event['isReplay']) is not bool
            or 'timestamp' in event and not isinstance(event['timestamp'], str)):
        return False
    if 'uuid' in event:
        try:
            uuid.UUID(event['uuid'])
        except (ValueError, TypeError, AttributeError):
            return False
    message = event['message']
    if not isinstance(message, dict) or set(message) != {'role', 'content'} or message['role'] != 'user':
        return False
    content = message['content']
    return isinstance(content, str) or (isinstance(content, list) and bool(content) and all(
        isinstance(block, dict) and set(block) == {'type', 'text'} and block['type'] == 'text'
        and isinstance(block['text'], str) for block in content))


class _ClaudeReceiptDiagnostics:
    """Describe format-stage boundaries without retaining response content.

    These observations never participate in stream acceptance. Known schema
    keys and hashes permit a later audit without storing arbitrary model keys,
    structured values, assistant text or deliberation.
    """
    def __init__(self, schema):
        properties = schema.get('properties') if isinstance(schema, dict) else None
        self.schema_keys = set(properties) if isinstance(properties, dict) else set()
        self.event_index = 0
        self.init_count = 0

    @staticmethod
    def _identifier(value):
        return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,256}', value) else None

    def _shape(self, value):
        kind = ('null' if value is None else 'boolean' if type(value) is bool else
                'object' if isinstance(value, dict) else 'array' if isinstance(value, list) else
                'string' if isinstance(value, str) else 'number')
        result = {'type': kind, 'sha256': hashlib.sha256(json.dumps(
            value, sort_keys=True, ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()}
        if isinstance(value, dict):
            known = sorted(set(value) & self.schema_keys)
            result.update(keys=known[:32], unknown_key_count=len(set(value) - self.schema_keys),
                          keys_truncated=len(known) > 32)
        return result

    def observe(self, raw, stream):
        self.event_index += 1
        try:
            event = adapters._strict_json(raw)
        except (ValueError, UnicodeError, RecursionError):
            return []
        if not isinstance(event, dict):
            return []
        base = {'event_index': self.event_index, 'after_terminal_index': stream.terminal_count}
        kind = event.get('type')
        if kind == 'system' and event.get('subtype') == 'init':
            self.init_count += 1
            return [{**base, 'type': 'native_format_init', 'init_count': self.init_count,
                     'session_id': _session_identifier(event.get('session_id'))}]
        if kind == 'result':
            subtype = event.get('subtype')
            item = {**base, 'type': 'native_format_terminal', 'terminal_index': stream.terminal_count + 1,
                    'event_type': 'result', 'subtype': subtype if subtype in {
                        'success', 'error_during_execution', 'error_max_turns', 'error_max_budget_usd',
                        'error_max_structured_output_retries'} else 'unknown',
                    'is_error': event.get('is_error') if type(event.get('is_error')) is bool else None,
                    'session_id': _session_identifier(event.get('session_id')), 'init_count': self.init_count,
                    'structured_output_present': 'structured_output' in event,
                    'ordinary_tool_calls': stream.calls, 'ordinary_tool_results': stream.results,
                    'ordinary_tools_closed': set(stream.tools) == stream.finished_tools}
            if 'structured_output' in event:
                item['structured_output'] = self._shape(event['structured_output'])
            return [item]
        message = event.get('message')
        content = message.get('content', []) if isinstance(message, dict) else []
        observations = []
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if kind == 'assistant' and block.get('type') == 'tool_use' and block.get('name') == 'StructuredOutput':
                observations.append({**base, 'type': 'native_format_call',
                    'tool_use_id': self._identifier(block.get('id')), 'input_present': 'input' in block,
                    **({'input': self._shape(block['input'])} if 'input' in block else {})})
            elif (kind == 'user' and block.get('type') == 'tool_result'
                  and isinstance(block.get('tool_use_id'), str) and block['tool_use_id'] in stream.format_tools):
                identifier = block['tool_use_id']
                observations.append({**base, 'type': 'native_format_ack', 'tool_use_id': self._identifier(identifier),
                    'is_error': block.get('is_error') if type(block.get('is_error')) is bool else None,
                    'is_error_present': 'is_error' in block, 'paired': True,
                    'duplicate': identifier in stream.finished_format_tools})
        return observations


def _session_identifier(value):
    try:
        return str(uuid.UUID(value)) if isinstance(value, str) and str(uuid.UUID(value)) == value else None
    except (ValueError, TypeError, AttributeError):
        return None


def _receipt_event(agent, raw, *, format_tool_ids=None):
    """Retain tool evidence and terminal metadata, never model deliberation.

    These receipts are still private: real tool arguments and results can
    contain project data. Chat/final text lives only in the normal result.
    """
    try:
        event = adapters._strict_json(raw)
    except (ValueError, UnicodeError, RecursionError):
        return {'type': 'protocol_invalid'}
    if not isinstance(event, dict):
        return {'type': 'protocol_invalid'}
    kind = event.get('type')
    if not isinstance(kind, str):
        return {'type': 'protocol_invalid'}
    if agent == 'codex':
        if kind in {'item.started', 'item.updated', 'item.completed'}:
            item = event.get('item')
            if isinstance(item, dict) and item.get('type') == 'error':
                return {'type': kind, 'item': {'type': 'error',
                    'code': adapters._provider_error_code(item.get('message'))}}
            if not isinstance(item, dict) or item.get('type') not in _CODEX_TOOLS:
                return None
            fields = {'id', 'type', 'status', 'command', 'aggregated_output',
                      'exit_code', 'changes', 'server', 'tool', 'arguments', 'result'}
            return {'type': kind, 'item': {k: v for k, v in item.items() if k in fields}}
        if kind == 'thread.started':
            return {'type': kind, 'thread_id': event.get('thread_id')}
        if kind in {'turn.started', 'turn.completed', 'turn.failed', 'error'}:
            return {'type': kind, 'usage': adapters._usage(event.get('usage')),
                    **({'code': 'codex_stream_diagnostic'} if kind == 'error' else {})}
        return None
    if _claude_future_system_notice(event):
        # Labels only: a future notice's body may quote prompts or paths.
        return {'type': 'native_protocol_notice', 'event_type': 'system', 'event_subtype': event['subtype']}
    if kind == 'system' and event.get('subtype') == 'permission_denied':
        if _claude_permission_denied_valid(event):
            # Human-readable denial text may contain paths or private context.
            return {key: event[key] for key in ('type', 'subtype', 'tool_name', 'tool_use_id', 'session_id', 'uuid')}
        return None
    if kind == 'tool_progress':
        # Keep liveness diagnostics even when strict stream validation rejects
        # them. Never retain arbitrary extra fields, output or nested payloads.
        value = {'type': kind}
        invalid = []
        for key in ('tool_use_id', 'tool_name'):
            item = event.get(key)
            if isinstance(item, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,256}', item):
                value[key] = item
            else:
                invalid.append(key)
        if _nonnegative_number(event.get('elapsed_time_seconds')):
            value['elapsed_time_seconds'] = event['elapsed_time_seconds']
        else:
            invalid.append('elapsed_time_seconds')
        if 'heartbeat' in event:
            if type(event['heartbeat']) is bool:
                value['heartbeat'] = event['heartbeat']
            else:
                invalid.append('heartbeat')
        if invalid:
            value['invalid_fields'] = invalid
        return value
    if kind == 'assistant':
        error_metadata = None
        if event.get('isApiErrorMessage') is True:
            # Retain only structural provider labels for quota diagnosis; no
            # error prose, reset text, request IDs or deliberation is persisted.
            value = {'type': kind, 'isApiErrorMessage': True}
            for key in ('session_id', 'sessionId'):
                try:
                    value[key] = str(uuid.UUID(event[key]))
                except (KeyError, ValueError, TypeError, AttributeError):
                    pass
            value['parent_present'] = any(event.get(key) is not None for key in
                ('parent_tool_use_id', 'parentToolUseID'))
            value['sidechain'] = event.get('isSidechain') is True
            for key, allowed in (('error', {'rate_limit'}), ('apiError', {'usage_limit_reached'})):
                if isinstance(event.get(key), str) and event[key] in allowed:
                    value[key] = event[key]
            error_metadata = value
        message = event.get('message')
        content = message.get('content', []) if isinstance(message, dict) else []
        blocks = [{k: block[k] for k in ('type', 'id', 'name', 'input') if k in block}
                  for block in content if isinstance(block, dict)
                  and block.get('type') == 'tool_use'
                  and _claude_tool_name_valid(block.get('name'))
                  and block.get('name') != 'StructuredOutput'] if isinstance(content, list) else []
        if error_metadata is not None:
            if blocks:
                error_metadata['message'] = {'content': blocks}
            return error_metadata
        return {'type': kind, 'message': {'content': blocks}} if blocks else None
    if kind == 'user':
        message = event.get('message')
        content = message.get('content', []) if isinstance(message, dict) else []
        blocks = []
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict) or block.get('type') != 'tool_result':
                continue
            if (isinstance(block.get('tool_use_id'), str)
                    and block['tool_use_id'] in (format_tool_ids or set())):
                continue
            value = {k: block[k] for k in ('type', 'tool_use_id', 'is_error') if k in block}
            output = block.get('content')
            if isinstance(output, str):
                value['content'] = output
            elif isinstance(output, list):
                value['content'] = [{'type': 'text', 'text': item['text']} for item in output
                                    if isinstance(item, dict) and item.get('type') == 'text'
                                    and isinstance(item.get('text'), str)]
            blocks.append(value)
        return {'type': kind, 'message': {'content': blocks}} if blocks else None
    if kind == 'system' and event.get('subtype') == 'init':
        return {'type': kind, 'subtype': 'init', 'session_id': event.get('session_id')}
    if kind == 'result':
        value = {k: event[k] for k in ('type', 'subtype', 'session_id', 'is_error') if k in event}
        for key, allowed in (('error', {'rate_limit'}), ('apiError', {'usage_limit_reached'})):
            if isinstance(event.get(key), str) and event[key] in allowed:
                value[key] = event[key]
        value['usage'] = adapters._usage(event.get('usage'))
        if adapters._claude_native_error_code(event, event.get('session_id')) == 'subscription_limit_reached':
            value['quota_failure'] = 'provider_quota_exhausted'
        return value
    return None


def claude_quota_recovery_proof(cwd, session_id, *, claimed_at, finished_at, validate_prompt, receipt_dir, home=None):
    """Bind a legacy terminal-only refusal to official owned-session metadata.

    A result string alone is insufficient historical evidence. Require this
    exact host prompt, a native API quota error and the unique zero-tool receipt.
    Never export provider prose, native API parameters or user instructions.
    """
    from datetime import datetime
    import stat
    session_id = str(uuid.UUID(session_id))
    path = session_context.claude_session_file(adapters.native_home('claude', home), cwd, session_id)
    if any(part.is_symlink() for part in (path, *path.parents)):
        return None
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            return None
        active, prompt_hash, quota, prompt_uuid, error_uuid = False, None, False, None, None
        digest = hashlib.sha256()
        for raw in stream:
            if not raw.endswith(b'\n'):
                return None
            row = adapters._strict_json(raw)
            if not isinstance(row, dict):
                return None
            # These are native transcript indexes/accounting, not new turns.
            # Recognize their complete shapes; unknown or executable tails fail.
            metadata = False
            if active and row.get('sessionId') == session_id:
                keys = set(row)
                kind = row.get('type')
                if (kind == 'last-prompt' and keys == {'type', 'lastPrompt', 'leafUuid', 'sessionId'}
                        and row.get('leafUuid') is not None and row.get('leafUuid') in {prompt_uuid, error_uuid}
                        and isinstance(row.get('lastPrompt'), str) and len(row['lastPrompt']) <= 500):
                    metadata = True
                elif not quota and row == {'type': 'mode', 'mode': 'normal', 'sessionId': session_id}:
                    metadata = True
                elif not quota and kind == 'session-owner' and keys == {'type', 'sessionId', 'accountUuid', 'organizationUuid'}:
                    metadata = all(str(uuid.UUID(row[key])) == row[key] for key in ('accountUuid', 'organizationUuid'))
                elif (not quota and kind == 'atis-latch' and keys == {'type', 'sessionId', 'atis'}
                      and isinstance(row.get('atis'), str) and len(row['atis']) <= 512):
                    metadata = True
                elif quota and kind == 'cost-state':
                    numbers = {'totalCostUSD', 'totalAPIDuration', 'totalAPIDurationWithoutRetries', 'totalToolDuration',
                               'totalLinesAdded', 'totalLinesRemoved', 'totalDuration', 'startTime'}
                    metadata = (keys == numbers | {'type', 'sessionId', 'modelUsage', 'hasUnknownModelCost'}
                        and all(_nonnegative_number(row[key]) for key in numbers)
                        and isinstance(row['modelUsage'], dict) and type(row['hasUnknownModelCost']) is bool)
            if metadata:
                digest.update(raw)
                continue
            if quota:
                return None
            timestamp = row.get('timestamp')
            try:
                timestamp = datetime.fromisoformat(timestamp.replace('Z', '+00:00')).timestamp()
            except (ValueError, TypeError, AttributeError):
                if active:
                    return None
                continue
            if not claimed_at <= timestamp <= finished_at:
                if active:
                    return None
                continue
            if row.get('sessionId') != session_id or row.get('isSidechain') is True:
                if active:
                    return None
                continue
            message = row.get('message') or {}
            if row.get('type') == 'user':
                if active:
                    return None
                content = message.get('content')
                text = content if isinstance(content, str) else (content[0].get('text')
                    if isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict) and content[0].get('type') == 'text' else None)
                if not isinstance(text, str) or not validate_prompt(text):
                    return None
                active = True
                prompt_uuid = row.get('uuid')
                prompt_hash = hashlib.sha256(text.encode()).hexdigest()
            elif active and row.get('type') == 'assistant':
                if (row.get('isApiErrorMessage') is not True or row.get('error') != 'rate_limit'
                        or row.get('apiError') != 'usage_limit_reached'
                        or adapters._claude_native_error_code(row, session_id) != 'subscription_limit_reached'):
                    return None
                quota = True
                error_uuid = row.get('uuid')
            elif active and row.get('type') != 'api-request':
                return None
            if active:
                digest.update(raw)
        after = os.fstat(stream.fileno())
    if (not quota or (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns)):
        return None
    directory = Path(receipt_dir)
    if any(part.is_symlink() for part in (directory, *directory.parents)):
        return None
    receipts = []
    for entry in directory.iterdir():
        if entry.suffix != '.jsonl' or entry.is_symlink():
            continue
        info = entry.stat()
        if not claimed_at <= info.st_mtime <= finished_at:
            continue
        with os.fdopen(os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            initial = os.fstat(stream.fileno())
            if not stat.S_ISREG(initial.st_mode) or initial.st_nlink != 1:
                return None
            raw = stream.read(16385)
            final = os.fstat(stream.fileno())
        if ((initial.st_ino, initial.st_size, initial.st_mtime_ns) != (final.st_ino, final.st_size, final.st_mtime_ns)
                or len(raw) > 16384 or len(raw) != initial.st_size):
            return None
        rows = [adapters._strict_json(line) for line in raw.splitlines()]
        # A label-only future notice is neither a tool nor a second terminal.
        rows = [row for row in rows if not (isinstance(row, dict) and row.get('channel') == 'stdout'
                and isinstance(row.get('data'), dict) and row['data'].get('type') == 'native_protocol_notice'
                and 'diagnostics' not in row)]
        if len(rows) != 2 or any(not isinstance(row, dict) or row.get('channel') != 'stdout' for row in rows):
            continue
        init, end = (row.get('data', {}) for row in rows)
        if (init != {'type': 'system', 'subtype': 'init', 'session_id': session_id}
                or end.get('session_id') != session_id or end.get('type') != 'result'
                or end.get('subtype') != 'success' or end.get('is_error') is not True):
            continue
        terminals = [item for row in rows for item in row.get('diagnostics', []) if item.get('type') == 'native_format_terminal']
        if (len(terminals) != 1 or terminals[0].get('ordinary_tool_calls') != 0
                or terminals[0].get('ordinary_tool_results') != 0 or terminals[0].get('ordinary_tools_closed') is not True
                or terminals[0].get('terminal_index') != 1 or terminals[0].get('init_count') != 1):
            return None
        receipts.append(hashlib.sha256(raw).hexdigest())
    if len(receipts) != 1:
        return None
    return {'sha256': digest.hexdigest(), 'prompt_sha256': prompt_hash, 'native_receipt_sha256': receipts[0],
            'reason': 'provider_quota_exhausted'}


def native_command(agent, session_id=None, *, permission='read_only',
                   schema_json=None, schema_path=None, runtime_settings=None, user_language=None,
                   readable_directories=()):
    """Build argv from this installation's documented CLI flags; never a shell.

    readable_directories: directories outside cwd the call must be able to read:
    the call's own (its context file) and the folder of the earlier session's
    log. Codex reads anywhere under every sandbox used here; Claude Code's file
    tools read outside the working directories only in bypassPermissions and not
    under --restricted or the user's blockReadsOutsideWorkingDirectories, so they
    are added as working directories.
    """
    if permission not in _PERMISSIONS:
        raise ValueError('invalid native permission')
    choice = dict(runtime_settings) if isinstance(runtime_settings, dict) else runtime_settings or {}
    compact_early = choice.pop('compact_early', False) if isinstance(choice, dict) else False
    if (not isinstance(choice, dict) or set(choice) - {'model', 'effort'} or type(compact_early) is not bool
            or any(v is not None and (not isinstance(v, str) or not v or len(v) > 200
                   or any(ord(c) < 32 for c in v)) for v in choice.values())):
        raise ValueError('invalid runtime settings')
    if session_id is not None:
        try:
            uuid.UUID(session_id)
        except (ValueError, TypeError, AttributeError):
            raise ValueError('session_id must be an explicit UUID') from None
    if agent == 'codex':
        sandbox = {'plan': 'read-only', 'read_only': 'read-only',
                   'workspace_write': 'workspace-write', 'full_access': 'danger-full-access'}[permission]
        command = [adapters.find_codex(), 'exec', '--json', '--skip-git-repo-check',
                   '-s', sandbox, '-c', 'forced_login_method="chatgpt"',
                   '-c', 'approval_policy="never"', '-c', 'model_provider="openai"',
                   *_codex_inbox_hook_flags()]
        if permission in {'read_only', 'workspace_write'}:
            # Historical modes retain their original bounds. New native modes
            # inherit the user's rules, tools and integrations without overrides.
            # Hooks stay on for the inbox hook: the user's config, and with it the
            # trust that lets any hook of the user's or of a project run, is not
            # read here, so those still do not run. An administrator's managed
            # hooks (/etc/codex, MDM) run, as in every Codex session of this machine.
            command += ['--ignore-user-config', '--ignore-rules', '-c', 'mcp_servers={}']
            for feature in ('plugins', 'apps', 'remote_plugin', 'multi_agent', 'multi_agent_v2'):
                command += ['--disable', feature]
        if schema_json is not None:
            if schema_path is None:
                raise ValueError('Codex response schema requires a private file')
            command += ['--output-schema', schema_path]
        if session_id:
            command += ['resume', session_id]
        if choice.get('model') is not None:
            command += ['--model', choice['model']]
        if choice.get('effort') is not None:
            command += ['-c', 'model_reasoning_effort=' + json.dumps(choice['effort'])]
        return command + adapters.compact_early_flags('codex', compact_early) + ['-']
    if agent == 'claude':
        # The prompt's own copy of this rule is summarized away when a long resumed
        # session compacts; the system prompt is sent with every call. It names the
        # language, because the summary may no longer hold the goal it was written in.
        # The English summary still outweighed it, so hooks carry the rule across it too.
        rule = language_rule(user_language)
        command = [adapters.find_claude(), '--settings', _claude_settings(rule),
                   '-p', '--output-format', 'stream-json', '--verbose',
                   '--permission-prompts', 'none', '--append-system-prompt', rule]
        if readable_directories:
            # A flag always follows: --add-dir takes every value up to the next one.
            command += ['--add-dir', *(str(directory) for directory in readable_directories)]
        if permission in {'plan', 'full_access'}:
            command += ['--permission-mode', 'plan' if permission == 'plan' else 'bypassPermissions',
                        '--disallowedTools=' + _CLAUDE_WAKEUP_TOOLS]
        else:
            # Compatibility only: existing restricted requests must not gain
            # native capabilities merely because the application was upgraded.
            command += ['--safe-mode', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
                        '--disable-slash-commands', '--no-chrome', '--restricted', '--permission-mode',
                        'acceptEdits' if permission == 'workspace_write' else 'dontAsk',
                        '--tools', 'Read,Glob,Grep,Edit,Write,NotebookEdit'
                        if permission == 'workspace_write' else 'Read,Glob,Grep']
        if schema_json is not None:
            command += ['--json-schema', schema_json]
        if session_id:
            command += ['--resume', session_id]
        if choice.get('model') is not None:
            command += ['--model', choice['model']]
        if choice.get('effort') is not None:
            command += ['--effort', choice['effort']]
        return command + adapters.compact_early_flags('claude', compact_early)
    raise ValueError('agent must be codex or claude')


def _processes():
    """Read process identities so cleanup never targets a reused PID by name."""
    # lstart is localized: zh/ja dates such as "三 10月/14" split into fewer
    # fields, silently dropping processes from cleanup. Parse the C locale.
    completed = subprocess.run(['ps', '-axo', 'pid=,ppid=,pgid=,lstart=,stat='],
                               capture_output=True, timeout=10, check=False,
                               env={**adapters._environment(), 'LC_ALL': 'C'})
    if completed.returncode:
        raise RuntimeError('native_process_inspection_failed')
    result = {}
    for line in completed.stdout.decode('utf-8', 'replace').splitlines():
        parts = line.split()
        if len(parts) >= 9:
            try:
                result[int(parts[0])] = (int(parts[1]), int(parts[2]),
                                        ' '.join(parts[3:8]), parts[8])
            except ValueError:
                continue
    return result


def _cpu_seconds(text):
    """ps cumulative CPU time: [[dd-]hh:]mm:ss[.ss]."""
    days, _, rest = text.rpartition('-')
    parts = rest.split(':')
    try:
        seconds = sum(float(value) * 60 ** index for index, value in enumerate(reversed(parts)))
        return seconds + (int(days) * 86400 if days else 0)
    except ValueError:
        return None


def _libproc():
    if sys.platform != 'darwin':
        return None
    import ctypes
    import ctypes.util
    try:
        library = ctypes.CDLL(ctypes.util.find_library('proc') or '/usr/lib/libproc.dylib')
        library.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        library.proc_pidinfo.restype = ctypes.c_int
    except (OSError, AttributeError):
        return None
    return library


_LIBPROC = _libproc()
_PROC_PIDTASKINFO, _TASKINFO_SIZE = 4, 96  # struct proc_taskinfo: six uint64 then twelve int32


_DAYS = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')
_MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
_WATCH_PS_SECONDS = 2
_WATCH_LOCK = threading.Lock()
_WATCH_TRUSTED = None  # Whether the system's own table has been seen to agree with ps.


def _libc():
    if sys.platform != 'darwin':
        return None
    import ctypes
    import ctypes.util
    try:
        library = ctypes.CDLL(ctypes.util.find_library('c') or '/usr/lib/libSystem.B.dylib')
        library.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                                   ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
        library.sysctl.restype = ctypes.c_int
    except (OSError, AttributeError):
        return None
    return library


_LIBC = _libc()
_KINFO_PROC_SIZE = 648  # struct kinfo_proc on 64-bit macOS


def _processes_without_ps():
    """_processes() asked of the system directly, in one call; None where that cannot be done.

    The same parent, group and start time as ps prints them, so an identity
    recorded from one table is recognized in the other. One call for the whole
    table: asking process by process took and gave back the interpreter lock
    tens of thousands of times a second with four calls at work.
    """
    if _LIBC is None:
        return None
    import ctypes
    import struct
    try:
        name = (ctypes.c_int * 3)(1, 14, 0)  # CTL_KERN, KERN_PROC, KERN_PROC_ALL
        size = ctypes.c_size_t(0)
        if _LIBC.sysctl(name, 3, None, ctypes.byref(size), None, 0):
            return None
        buffer = ctypes.create_string_buffer(size.value + 64 * _KINFO_PROC_SIZE)  # Room for what starts meanwhile.
        size = ctypes.c_size_t(len(buffer))
        if _LIBC.sysctl(name, 3, buffer, ctypes.byref(size), None, 0):
            return None
    except (AttributeError, OSError, ValueError):
        return None
    data = buffer.raw[:size.value]
    if not data or len(data) % _KINFO_PROC_SIZE:
        return None
    # ps reads the system's time zone each time it starts; this process read it when it started.
    time.tzset()
    result, texts = {}, {}
    for offset in range(0, len(data), _KINFO_PROC_SIZE):
        started = struct.unpack_from('q', data, offset)[0]
        pid = struct.unpack_from('i', data, offset + 40)[0]
        parent, group = struct.unpack_from('ii', data, offset + 560)
        if pid <= 0:
            continue  # The kernel itself, which ps leaves out.
        text = texts.get(started)
        if text is None:
            text = texts[started] = _started_text(started)
        result[pid] = (parent, group, text, 'Z' if data[offset + 36] == 5 else 'S')
    return result


def _started_text(epoch):
    """A start time as _processes() keeps the one ps prints: 'Mon Jan 5 03:04:05 2026'."""
    at = time.localtime(epoch)
    return '%s %s %d %02d:%02d:%02d %d' % (
        _DAYS[at.tm_wday], _MONTHS[at.tm_mon - 1], at.tm_mday, at.tm_hour, at.tm_min, at.tm_sec, at.tm_year)


def _without_ps_agrees():
    """Compare the direct table with ps once: it is used only where every process in both is the same in both."""
    global _WATCH_TRUSTED
    with _WATCH_LOCK:
        if _WATCH_TRUSTED is None:
            agreed = False
            for _attempt in range(2):  # A process that ended between the two reads is not a disagreement.
                direct, printed = _processes_without_ps(), _processes()
                if direct is None:
                    break
                common = direct.keys() & printed.keys()
                if os.getpid() in common and all(direct[pid][:3] == printed[pid][:3] for pid in common):
                    agreed = True
                    break
            _WATCH_TRUSTED = agreed
        return _WATCH_TRUSTED


class _ProcessWatch:
    """The process table for one call's tracker.

    The tracker asks ten times a second for as long as a call runs, to catch a
    child before its parent exits. Starting ps each time cost a quarter of a
    core for every call at work (a real machine of 1,100 processes, 2026-12-11).
    Between looks with ps, at the start and every two seconds, it reads the
    system's own table. Cleanup always uses ps.
    """

    def __init__(self):
        self._printed = None

    def table(self):
        now = time.monotonic()
        if self._printed is not None and now - self._printed < _WATCH_PS_SECONDS and _without_ps_agrees():
            table = _processes_without_ps()
            if table is not None:
                return table
        table = _processes()
        self._printed = now
        return table


def _times_run(pid):
    """How many times a process has run: its context switches and system calls, or None if unknown.

    A process blocked on a read nobody will satisfy keeps the same count; one that
    wakes to poll, read a line or print progress does not.
    """
    if _LIBPROC is not None:
        import ctypes
        import struct
        buffer = ctypes.create_string_buffer(_TASKINFO_SIZE)
        if _LIBPROC.proc_pidinfo(pid, _PROC_PIDTASKINFO, 0, buffer, _TASKINFO_SIZE) != _TASKINFO_SIZE:
            return None
        fields = struct.unpack('6Q12i', buffer.raw)
        return fields[12], fields[13], fields[14]  # Mach calls, Unix calls, context switches
    try:
        status = Path(f'/proc/{pid}/status').read_text()
    except OSError:
        return None
    switches = re.findall(r'^(?:non)?voluntary_ctxt_switches:\s*(\d+)$', status, re.M)
    return tuple(int(value) for value in switches) if len(switches) == 2 else None


def _process_details():
    """pid -> (ppid, start epoch, cumulative CPU seconds, command, process group) for every process."""
    completed = subprocess.run(['ps', '-axo', 'pid=,ppid=,pgid=,lstart=,time=,command='],
                               capture_output=True, timeout=10, check=False,
                               env={**adapters._environment(), 'LC_ALL': 'C'})
    if completed.returncode:
        raise RuntimeError('native_process_inspection_failed')
    result = {}
    for line in completed.stdout.decode('utf-8', 'replace').splitlines():
        parts = line.split(None, 9)
        if len(parts) < 9:
            continue
        try:
            pid, parent, group = int(parts[0]), int(parts[1]), int(parts[2])
            birth = time.mktime(time.strptime(' '.join(parts[3:8]), '%a %b %d %H:%M:%S %Y'))
        except (ValueError, OverflowError):
            continue
        cpu = _cpu_seconds(parts[8])
        if cpu is not None:
            result[pid] = (parent, birth, cpu, parts[9] if len(parts) > 9 else '', group)
    return result


def _cli_bundle(command):
    """The app bundle a CLI runs from (its outermost .app), if its path shows one."""
    end = command.find('.app/')
    if end < 0 or ' ' in command[:end]:
        return None
    return command[:end + 4] + '/'


def _cli_helper(cli_command, command):
    """A program from the CLI's own bundle that is not the CLI itself.

    Codex starts node_repl and codex-code-mode-host from ChatGPT.app well after
    launch and leaves them idle between uses: they are its own servers, not a
    command, and ending them every 30 minutes only broke its tools.
    """
    bundle = _cli_bundle(cli_command)
    return (bundle is not None and command.startswith(bundle)
            and command.split(' ', 1)[0] != cli_command.split(' ', 1)[0])


def _tool_trees(cli_pid, table):
    """Each command the CLI is running now: its root process and every process under it.

    A command is a child the CLI started after its first seconds that is not one
    of its MCP servers or other helpers from its own bundle. Codex and Claude
    Code both run commands as children.
    """
    cli = table.get(cli_pid)
    if cli is None:
        return {}
    children = {}
    for pid, row in table.items():
        children.setdefault(row[0], []).append(pid)
    trees = {}
    for root in children.get(cli_pid, ()):
        parent, birth, _cpu, command = table[root][:4]
        if (birth < cli[1] + _TOOL_START_GRACE_SECONDS or 'mcp' in command.lower()
                or _cli_helper(cli[3], command)):
            continue
        members, pending = set(), [root]
        while pending:
            pid = pending.pop()
            if pid not in members:
                members.add(pid)
                pending.extend(children.get(pid, ()))
        trees[(root, birth)] = members
    return trees


def _end_tree(members, table):
    """Stop one command's processes, checking each is still the one seen."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        current = _process_details()
        alive = [pid for pid in members if pid in current and current[pid][1] == table[pid][1]]
        if not alive:
            return True
        for pid in alive:
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        time.sleep(2)
    current = _process_details()
    return not any(pid in current and current[pid][1] == table[pid][1] for pid in members)


def interrupt_tools(cli_pid):
    """End every command a native call is running now; the call itself carries on.

    Returns how many commands were stopped. The user's way out of a command the
    partner is waiting on, as Esc or Ctrl+C would be in the CLI.
    """
    table = _process_details()
    trees = _tool_trees(cli_pid, table)
    for members in trees.values():
        _end_tree(members, table)
    return len(trees)


class _StuckTools:
    """Watch the commands of one call and end any that has stopped using CPU."""

    def __init__(self, cli_pid, clock=time.monotonic):
        self.cli_pid, self.clock, self.windows = cli_pid, clock, {}

    def check(self):
        """End the idle commands; return (idle seconds, command count) for each ended."""
        table = _process_details()
        trees = _tool_trees(self.cli_pid, table)
        now, ended = self.clock(), []
        for key in list(self.windows):
            if key not in trees:
                del self.windows[key]
        for key, members in trees.items():
            group = table[key[0]][4]
            own = [pid for pid in members if table[pid][4] == group]
            cpu = sum(table[pid][2] for pid in own)
            helped = sum(table[pid][2] for pid in members if table[pid][4] != group)
            ran = {(pid, table[pid][1]): _times_run(pid) for pid in own}
            known = {member: count for member, count in ran.items() if count is not None}
            start = self.windows.get(key)
            if (start is None or cpu - start[1] >= STUCK_TOOL_CPU_SECONDS
                    or helped - start[3] >= STUCK_TOOL_HELPER_CPU_SECONDS
                    or (known and known != start[2])):
                # Busy, one of its own processes ran since the last look, or what
                # it started is still working: not stuck.
                self.windows[key] = (now, cpu, known, helped)
                continue
            if now - start[0] >= STUCK_TOOL_IDLE_SECONDS:
                _end_tree(members, table)
                del self.windows[key]
                ended.append(round(now - start[0]))
        return ended


def end_orphaned(pid, launched_at):
    """End what a launch this host no longer runs left behind; True while any of it is alive.

    A launch starts its own process group, so the group's ID is its PID. The
    leader is this launch only if it started when the launch was recorded: a
    PID the system has since given to another program is left alone, and
    means the launch itself is gone.
    """
    table = _processes()
    leader = table.get(pid)
    if leader is not None and 'Z' not in leader[3]:
        try:
            started = time.mktime(time.strptime(leader[2], '%a %b %d %H:%M:%S %Y'))
        except (ValueError, OverflowError):
            return False
        if not launched_at - 5 <= started <= launched_at + 2:
            return False
    if not any(row[1] == pid and 'Z' not in row[3] for row in table.values()):
        return False
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        return False
    return True


def _remember(pid, owned, table):
    """Record the launch group and the children of processes already recorded.

    A recorded parent counts only while the table still shows that same
    process. Over a long call the system gives the PID of a child that
    exited to an unrelated program, and what that program starts is not ours.
    """
    changed = True
    while changed:
        changed = False
        for child, (parent, group, birth, _state) in table.items():
            live_parent = parent in owned and parent in table and table[parent][2] == owned[parent]
            # A recorded number that is ours again under a new start time is a new process of ours.
            if (child == pid or group == pid or live_parent) and owned.get(child) != birth:
                owned[child] = birth
                changed = True


async def _cleanup(process, owned):
    """Terminate the launch group and observed detached children, then verify."""
    confirmed = False
    try:
        table = await asyncio.to_thread(_processes)
        _remember(process.pid, owned, table)
        for sig in (signal.SIGTERM, signal.SIGKILL):
            table = await asyncio.to_thread(_processes)
            # A session/group is ours only while a recorded identity matches.
            if any(pid in owned and row[2] == owned[pid] and row[1] == process.pid
                   for pid, row in table.items()):
                try:
                    os.killpg(process.pid, sig)
                except ProcessLookupError:
                    pass
            for pid, birth in owned.items():
                row = table.get(pid)
                if row and row[2] == birth and row[1] != process.pid and 'Z' not in row[3]:
                    try:
                        os.kill(pid, sig)
                    except ProcessLookupError:
                        pass
            try:
                await asyncio.wait_for(asyncio.shield(process.wait()), 1)
            except asyncio.TimeoutError:
                pass
            await asyncio.sleep(0.05)
        # A killed child (a CLI's MCP server, say) can take a moment to exit,
        # longer on a busy machine; look again for a while before declaring it alive.
        deadline = time.monotonic() + _CLEANUP_SETTLE_SECONDS
        while True:
            table = await asyncio.to_thread(_processes)
            survivors = [pid for pid, row in table.items() if row[2] == owned.get(pid) and 'Z' not in row[3]]
            if not survivors or time.monotonic() >= deadline:
                break
            for pid in survivors:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            await asyncio.sleep(0.1)
        confirmed = not survivors
    except (OSError, subprocess.SubprocessError, RuntimeError):
        # Best effort group cleanup is still required if inspection fails;
        # absence cannot then be certified.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    return confirmed


async def _settle_cleanup(operation):
    """A repeated cancel cannot interrupt owned process cleanup halfway."""
    task = asyncio.create_task(operation)
    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            interrupted = True
    return task.result(), interrupted


class _Stream:
    def __init__(self, agent, structured, callback, *, expected_session=None):
        self.agent, self.structured, self.callback = agent, structured, callback
        self.expected_session = expected_session
        self.public_progress_ids = OrderedDict()
        self.final_lines = []
        self.events = []
        self.calls = self.results = 0
        self.failure = None
        self.tools = {}
        self.session_id = None
        self.possible_effects = False
        self.finished_tools = set()
        self.format_tools = set()
        self.finished_format_tools = set()
        self.terminal_count = 0
        self.codex_closed_tools_at_terminal = None
        self.tool_summaries = {}
        # Started tools this parser cannot name. One becomes a call only when
        # its result arrives, so calls and results stay paired either way.
        self.loose_tools = {}
        # Why the event just consumed was skipped; empty when it was understood.
        self.ignored = []
        # Codex reports each failed attempt to reach its model as a top-level
        # error and tries again by itself; the room shows that it is retrying.
        self.model_retries = 0
        # Claude Code says when it compacted the session (system compact_boundary).
        self.compacted = False
        # What adapters.claude_server_fault found in the finished turn, if anything.
        self.server_fault = None

    def ignore(self, code, *, effects=False):
        """Skip content this parser does not recognize; the call carries on.

        A newer CLI adds events, blocks and tools between releases, and the
        native tool lets all of them run. Not understanding one is no reason
        to end the call: it is noted for the receipt and left out of the tool
        counts. What may have been a tool is still reported as a possible side
        effect. Only a wrong session identity, a missing terminal, a nonzero
        exit or an unusable final answer fail a call: then there is no answer.
        """
        if code not in self.ignored:
            self.ignored.append(code)
        if effects:
            self.possible_effects = True

    def identity(self, value):
        try:
            uuid.UUID(value)
        except (ValueError, TypeError, AttributeError):
            self.failure = 'native_session_identity_mismatch'
            return
        if self.session_id is not None and self.session_id != value:
            self.failure = 'native_session_identity_mismatch'
        self.session_id = value

    async def activity(self, tool, state, *, identifier=None, exit_code=None, is_error=None,
                       elapsed_time_seconds=None, heartbeat=None):
        # Only finite protocol summaries and numeric status leave this parser.
        # Native arguments/output, URLs, paths and file names stay private.
        event = {'type': 'native_tool', 'kind': tool, 'state': state,
                 'description': {'started': '正在使用工具', 'running': '工具仍在运行', 'completed': '工具已返回',
                                 'failed': '工具返回失败'}[state]}
        event.update(self.tool_summaries.get(identifier, _activity_summary(tool, None)))
        if type(exit_code) is int:
            event['exit_code'] = exit_code
        if type(is_error) is bool:
            event['is_error'] = is_error
        if _nonnegative_number(elapsed_time_seconds):
            event['elapsed_time_seconds'] = elapsed_time_seconds
        if type(heartbeat) is bool:
            event['heartbeat'] = heartbeat
        self.events.append(event)
        if self.callback is not None:
            returned = self.callback(dict(event))
            if inspect.isawaitable(returned):
                await returned

    async def model_retrying(self):
        """A failed attempt to reach the model, which the CLI is retrying.

        Only the attempt number leaves the parser: the provider's message can
        quote request details. Nothing here ends or changes the call.
        """
        self.model_retries += 1
        if self.callback is not None:
            returned = self.callback({'type': 'native_model_retrying', 'attempt': self.model_retries})
            if inspect.isawaitable(returned):
                await returned

    async def public_progress(self, identifier, text, event, item):
        """Publish complete public speech; never infer speech from tool data.

        Missing identity or an ambiguous frame only suppresses this optional
        display. It must not change legacy parsing or the turn's final outcome.
        The host separately validates current ownership, epoch and cancellation.
        """
        if (self.failure is not None or self.session_id is None
                or self.expected_session is not None and self.session_id != self.expected_session
                or not isinstance(identifier, str)
                or re.fullmatch(r'[A-Za-z0-9_.:-]{1,256}', identifier) is None
                or identifier in self.public_progress_ids
                or not isinstance(text, str) or not text.strip()):
            return
        for frame in (event, item):
            if any(frame.get(key) is not None for key in
                   ('parent_tool_use_id', 'parentToolUseID', 'parent_thread_id', 'parent_session_id')):
                return
            if frame.get('isReplay') is True or frame.get('isSynthetic') is True or frame.get('isSidechain') is True:
                return
            if any(key in frame and frame[key] != self.session_id for key in
                   ('session_id', 'sessionId', 'thread_id')):
                return
        # Structured terminal protocol is handled only by the canonical final
        # parser. Do not leak a JSON candidate even when mislabelled commentary.
        if _structured_final_text(text):
            return
        try:
            encoded = text.encode('utf-8')
        except UnicodeError:
            return
        value = {'type': 'native_progress', 'item_id': identifier,
                 'session_id': self.session_id, 'text': text}
        if len(encoded) > _MAX_PUBLIC_PROGRESS_BYTES:
            value.update(text=encoded[:_MAX_PUBLIC_PROGRESS_BYTES].decode('utf-8', errors='ignore'),
                         truncated=True, original_characters=len(text))
        self.public_progress_ids[identifier] = None
        if len(self.public_progress_ids) > _PUBLIC_PROGRESS_CACHE_SIZE:
            # Bound memory, not the number of public messages in useful work.
            # The host retains durable job/item/body deduplication across this
            # rolling cache and process restarts.
            self.public_progress_ids.popitem(last=False)
        if self.callback is not None:
            returned = self.callback(value)
            if inspect.isawaitable(returned):
                await returned

    async def consume(self, raw):
        self.ignored = []
        try:
            event = adapters._strict_json(raw)
            if not isinstance(event, dict):
                raise ValueError
        except (ValueError, UnicodeError, RecursionError):
            self.ignore('native_protocol_invalid', effects=True)
            return
        kind = event.get('type')
        if not isinstance(kind, str):
            self.ignore('native_protocol_invalid', effects=True)
            return
        if self.agent == 'codex':
            if kind in {'thread.started', 'turn.started', 'turn.completed', 'turn.failed', 'error'}:
                self.final_lines.append(raw)
                if kind == 'thread.started':
                    self.identity(event.get('thread_id'))
                if kind == 'error':
                    await self.model_retrying()
                if kind in {'turn.completed', 'turn.failed'}:
                    self.terminal_count += 1
                    if kind == 'turn.completed' and not set(self.tools) - self.finished_tools:
                        self.codex_closed_tools_at_terminal = frozenset(self.tools)
                return
            if kind not in {'item.started', 'item.updated', 'item.completed'}:
                self.ignore('native_protocol_unknown', effects=True)
                return
            item = event.get('item')
            if not isinstance(item, dict):
                self.ignore('native_protocol_invalid', effects=True)
                return
            tool = item.get('type')
            if isinstance(tool, str) and tool in {'agent_message', 'reasoning', 'error'}:
                self.final_lines.append(raw)
                if (kind == 'item.completed' and tool == 'agent_message'
                        # exec's AgentMessageItem has text but no phase;
                        # reasoning is a separate item type. Some versions
                        # add phase, which must explicitly denote public speech.
                        and ('phase' not in item or item['phase'] == 'commentary')
                        and item.get('role', 'assistant') == 'assistant'):
                    await self.public_progress(item.get('id'), item.get('text'), event, item)
                return
            self.possible_effects = True
            known = isinstance(tool, str) and tool in _CODEX_TOOLS
            if not known:
                # An item kind a newer Codex added. It may be a tool, so it is
                # counted like one once it completes; its name and arguments
                # never leave this parser.
                self.ignore('native_tool_unknown')
                tool = 'unknown'
            identifier = item.get('id')
            if not isinstance(identifier, str):
                self.ignore('native_protocol_invalid')
                return
            inputs = ({key: item[key] for key in ('command', 'changes', 'server', 'tool', 'arguments') if key in item}
                      if known else None)
            if kind == 'item.started':
                if identifier not in self.tools and identifier not in self.loose_tools:
                    self.tool_summaries[identifier] = _activity_summary(tool, inputs)
                    if known:
                        self.tools[identifier] = tool
                        self.calls += 1
                    else:
                        self.loose_tools[identifier] = tool
                    await self.activity(tool, 'started', identifier=identifier)
            elif kind == 'item.completed':
                if identifier in self.finished_tools:
                    self.ignore('native_protocol_invalid')
                    return
                self.finished_tools.add(identifier)
                if identifier not in self.tools:
                    self.tools[identifier] = self.loose_tools.pop(identifier, tool)
                    self.tool_summaries.setdefault(identifier, _activity_summary(tool, inputs))
                    self.calls += 1
                self.results += 1
                tool = self.tools[identifier]
                failed = (item.get('status') in ('failed', 'declined')
                          or tool == 'command_execution' and type(item.get('exit_code')) is int
                          and item['exit_code'] != 0)
                await self.activity(tool, 'failed' if failed else 'completed',
                                    identifier=identifier, exit_code=item.get('exit_code'), is_error=failed)
        elif kind == 'tool_progress':
            identifier = event.get('tool_use_id')
            tool = self.tools.get(identifier) if isinstance(identifier, str) else None
            if tool is None and event.get('heartbeat') is True and isinstance(identifier, str):
                # Claude Code 2.1.316 foreground heartbeats append a counter
                # to the original tool ID. This alias is liveness only: it
                # must never register a new tool or authorize a tool result.
                alias = re.fullmatch(r'(.+)-heartbeat-([0-9]+)', identifier)
                if alias is not None:
                    identifier = alias[1]
                    tool = self.tools.get(identifier)
            if (tool is None or event.get('tool_name') != tool
                    or not _nonnegative_number(event.get('elapsed_time_seconds'))
                    or 'heartbeat' in event and type(event['heartbeat']) is not bool):
                # Liveness of a tool this parser did not see start, or in a
                # shape it cannot read: it shows nothing and counts nothing.
                self.ignore('native_protocol_invalid', effects=True)
                return
            if 'session_id' in event:
                self.identity(event['session_id'])
            if identifier not in self.finished_tools and self.failure is None:
                await self.activity(tool, 'running', elapsed_time_seconds=event['elapsed_time_seconds'],
                                    identifier=identifier, heartbeat=event.get('heartbeat'))
        elif kind == 'system':
            # Native system init/compaction/status carry no tool evidence.
            if event.get('subtype') == 'init':
                self.identity(event.get('session_id'))
                self.final_lines.append(raw)
            elif event.get('subtype') == 'permission_denied':
                if not _claude_permission_denied_valid(event):
                    self.ignore('native_protocol_invalid')
                elif self.session_id is None or event['session_id'] != self.session_id:
                    self.failure = 'native_session_identity_mismatch'
                elif self.tools.get(event['tool_use_id']) != event['tool_name']:
                    self.ignore('native_protocol_invalid')
                # Advisory denial is not a tool_result, completion or authority.
                # Keep waiting for the actual result; readonly argv is unchanged.
            elif event.get('subtype') == 'compact_boundary':
                self.compacted = True
            elif event.get('subtype') not in ('status', 'task_started', 'task_progress', 'task_notification'):
                valid = _claude_metadata_valid(event)
                if valid is None and not _claude_future_system_notice(event):
                    self.ignore('native_protocol_unknown')
                elif valid is None:
                    # Recorded as a label-only notice in the receipt. A
                    # session_id still has to match this owned session.
                    if 'session_id' in event:
                        self.identity(event['session_id'])
                elif not valid:
                    # A known notice in a shape a newer CLI changed. Nothing in
                    # it is trusted, its session field included.
                    self.ignore('native_protocol_invalid')
                elif 'session_id' in event:
                    self.identity(event['session_id'])
        elif kind == 'assistant':
            if event.get('isApiErrorMessage') is True:
                for key in ('session_id', 'sessionId'):
                    if key in event and (self.session_id is None or event[key] != self.session_id):
                        self.failure = 'native_session_identity_mismatch'
            self.final_lines.append(raw)
            message = event.get('message')
            if not isinstance(message, dict) or not isinstance(message.get('content'), list):
                self.ignore('native_protocol_invalid', effects=True)
                return
            public_message = (event.get('isApiErrorMessage') is not True
                              and event.get('session_id') == self.session_id
                              and 'parent_tool_use_id' in event and event['parent_tool_use_id'] is None
                              and message.get('role') == 'assistant')
            try:
                public_id = str(uuid.UUID(event.get('uuid'))) if public_message else None
            except (ValueError, TypeError, AttributeError):
                public_id = None
            if public_id is not None:
                for index, block in enumerate(message['content']):
                    if isinstance(block, dict) and block.get('type') == 'text':
                        await self.public_progress(public_id + ':' + str(index), block.get('text'), event, message)
            for block in message['content']:
                if not isinstance(block, dict):
                    self.ignore('native_protocol_invalid', effects=True)
                elif block.get('type') == 'tool_use':
                    tool = block.get('name')
                    if tool != 'StructuredOutput':
                        self.possible_effects = True
                    identifier = block.get('id')
                    if not isinstance(identifier, str):
                        self.ignore('native_protocol_invalid')
                        continue
                    # An ID names one tool for the whole call. A block that
                    # reuses it under another name is skipped; the first stands.
                    taken = (identifier in self.tools or identifier in self.loose_tools
                             or identifier in self.format_tools)
                    if not _claude_tool_name_valid(tool):
                        # A tool whose name this parser cannot read. Its result
                        # still pairs with it by ID; the name stays private.
                        self.ignore('native_tool_unknown')
                        if not taken:
                            self.loose_tools[identifier] = 'unknown'
                            self.tool_summaries[identifier] = _activity_summary('unknown', None)
                            await self.activity('unknown', 'started', identifier=identifier)
                        continue
                    if tool == 'StructuredOutput':
                        if identifier in self.tools or identifier in self.loose_tools:
                            self.ignore('native_protocol_invalid')
                        else:
                            self.format_tools.add(identifier)
                        continue
                    if taken and self.tools.get(identifier) != tool:
                        self.ignore('native_protocol_invalid')
                        continue
                    if not taken:
                        self.tools[identifier] = tool
                        self.tool_summaries[identifier] = _activity_summary(tool, block.get('input'))
                        self.calls += 1
                        await self.activity(tool, 'started', identifier=identifier)
                elif block.get('type') not in ('text', 'thinking', 'redacted_thinking'):
                    # A block kind a newer CLI added; it may be a tool.
                    self.ignore('native_protocol_unknown', effects=True)
        elif kind == 'user':
            if _claude_synthetic_user_text(event):
                if self.session_id is None or event['session_id'] != self.session_id:
                    self.failure = 'native_session_identity_mismatch'
                # Do not echo synthetic context into final output, usage,
                # tool receipts, progress, or host authority.
                return
            message = event.get('message', {})
            content = message.get('content', []) if isinstance(message, dict) else []
            if not isinstance(content, list) or not content:
                self.ignore('native_protocol_invalid')
                return
            for block in content:
                if not isinstance(block, dict) or block.get('type') != 'tool_result':
                    # Not a tool result: it completes nothing and is not read.
                    self.ignore('native_protocol_unknown')
                    continue
                identifier = block.get('tool_use_id')
                if not isinstance(identifier, str):
                    self.ignore('native_protocol_invalid', effects=True)
                    continue
                if identifier in self.format_tools:
                    if identifier in self.finished_format_tools:
                        self.ignore('native_protocol_invalid')
                    else:
                        self.finished_format_tools.add(identifier)
                    continue
                if identifier in self.loose_tools:
                    self.tools[identifier] = self.loose_tools.pop(identifier)
                    self.calls += 1
                tool = self.tools.get(identifier)
                if tool is None:
                    # The result of a tool this parser never saw start. It
                    # completes none of the tools it did see.
                    self.ignore('native_protocol_invalid', effects=True)
                    continue
                if identifier in self.finished_tools:
                    self.ignore('native_protocol_invalid')
                    continue
                self.finished_tools.add(identifier)
                self.results += 1
                failed = block.get('is_error') is True
                await self.activity(tool, 'failed' if failed else 'completed', identifier=identifier, is_error=failed)
        elif kind == 'result':
            self.terminal_count += 1
            self.identity(event.get('session_id'))
            self.final_lines.append(raw)
        elif kind not in {'rate_limit_event'}:
            self.ignore('native_protocol_unknown', effects=True)

    def result(self, exit_code, expected_session, *, allow_codex_nonterminal_diagnostics=False):
        allow_diagnostics = (allow_codex_nonterminal_diagnostics and self.agent == 'codex' and self.structured
            and exit_code == 0 and self.failure is None and self.terminal_count == 1
            and self.session_id is not None and (expected_session is None or self.session_id == expected_session)
            and self.codex_closed_tools_at_terminal == frozenset(self.tools)
            and not set(self.tools) - self.finished_tools)
        result = adapters.parse_events(self.agent, self.final_lines, structured=self.structured,
            allow_codex_nonterminal_diagnostics=allow_diagnostics)
        # This parser's sanitized tool receipts replace the legacy no-tools
        # marker. Provider error and quota classifications remain intact.
        result['events'] = [e for e in result['events'] if e['type'] != 'tool_observed'] + self.events
        actual = result.get('session_id')
        if self.terminal_count != 1:
            # A CLI that refuses the call before its turn begins (Codex over its input limit says
            # thread.started and exits 1) had no turn to cut short: it exited with an error. Told
            # apart, the room sets back that one task instead of doubting the session and stopping.
            refused = bool(exit_code) and self.terminal_count == 0 and not self.tools and len(self.final_lines) <= 1
            self.failure = self.failure or ('cli_nonzero_exit' if refused else 'protocol_turn_incomplete')
        if result['status'] == 'completed' and set(self.tools) - self.finished_tools:
            self.failure = self.failure or 'native_tool_result_missing'
        if actual is None or expected_session is not None and actual != expected_session:
            self.failure = self.failure or 'native_session_identity_mismatch'
        self.server_fault = None
        if self.failure:
            result.update(status='failed', text='', failure_code=self.failure)
        elif (self.agent == 'claude' and result['status'] != 'completed'
              and result.get('failure_code') != 'subscription_limit_reached'
              and (fault := adapters.claude_server_fault(self.final_lines)) is not None):
            # Claude Code says the model service ended the turn with its own error: the
            # room retries or hands the task over, as for any partner's provider_error.
            self.server_fault = fault
            result.update(status='failed', text='', failure_code='native_provider_error')
        elif exit_code and result.get('failure_code') != 'subscription_limit_reached':
            result.update(status='failed', failure_code='cli_nonzero_exit')
        elif result['status'] != 'completed' and 'failure_code' not in result:
            result['failure_code'] = 'protocol_turn_incomplete'
        if self.agent == 'claude':
            # The whole stream was read to its terminal, so no compact_boundary means none happened.
            result['context_compacted'] = self.compacted
        return result


# A Claude Code or Codex call runs under native_runner.py, apart from the host:
# its output goes to a file and its exit status is written down, so a host that
# stops (an upgrade, a quit, a crash) leaves it running and the next host can
# follow it from its records (resume_native). The records carry this version; a
# host that does not know a record's version does not follow it.
NATIVE_CALL_VERSION = 1
# How long a call may go on with no host following it before its runner ends it
# (time asleep does not count). A call that ends by itself before then is
# followed to its end by the next host whenever that starts.
UNCLAIMED_CALL_SECONDS = 2 * 3600
_RUNNER = Path(__file__).with_name('native_runner.py')
_LEASE_SECONDS = 1.0
_RUNNER_START_SECONDS = 30
_OUTPUT_POLL_SECONDS = (0.02, 0.25)
_RECORD_BYTES = 4 * 1024 * 1024


class NativeCallLost(Exception):
    """A recorded call that cannot be followed again; ``reason`` says why."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class NativeCall:
    """Where one native call keeps what outlives its host: a private, empty directory.

    Given to invoke_native by a host that wants the call to survive a restart,
    and to resume_native by the next host. detach() asks a running follow to let
    go instead of ending the call when it is next cancelled; ``following`` is
    true once the call's records are complete and a follow is reading it.
    """

    def __init__(self, directory):
        self.directory = Path(directory)
        self.detach_requested = False
        self.following = False

    def detach(self):
        self.detach_requested = True


def _read_record(path):
    """A record this version wrote, or None (missing, unreadable, not ours, another version)."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _RECORD_BYTES:
            return None
        data = b''
        while chunk := os.read(descriptor, 1 << 20):
            data += chunk
    except OSError:
        return None
    finally:
        os.close(descriptor)
    try:
        value = json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        return None
    return value if isinstance(value, dict) and value.get('version') == NATIVE_CALL_VERSION else None


def _write_record(path, value):
    path = Path(path)
    temporary = path.with_name('.' + path.name + '.' + uuid.uuid4().hex)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, 'w') as file:
            json.dump({'version': NATIVE_CALL_VERSION, **value}, file)
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _identity(value):
    """{'pid', 'started'} with a real PID and the start time ps printed, or None."""
    if (isinstance(value, dict) and type(value.get('pid')) is int and value['pid'] > 1
            and isinstance(value.get('started'), str) and value['started']):
        return {'pid': value['pid'], 'started': value['started']}
    return None


def call_cli_pid(directory):
    """The PID a recorded call's CLI runs as (see launch.json), or None. Reads only; for display."""
    try:
        launch = _read_record(Path(directory) / 'launch.json')
    except (OSError, TypeError, ValueError):
        return None
    cli = _identity(launch.get('cli')) if launch is not None else None
    return cli['pid'] if cli is not None else None


def _alive(table, identity):
    row = table.get(identity['pid']) if identity is not None else None
    return row is not None and row[2] == identity['started'] and 'Z' not in row[3]


def _pid_exists(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class _Launched:
    """A call's CLI as cleanup sees a process: its PID (it leads its own group) and its end.

    The CLI is its runner's child, not this host's, so its end is read from the
    runner's exit record. The runner is this host's child only when this host
    launched it (popen, reaped here); after a restart it is nobody's here.
    """

    def __init__(self, call, cli, runner, popen=None):
        self.call, self.cli, self.runner, self.popen = call, cli, runner, popen
        self.pid = cli['pid']
        self.returncode = self.ended = None
        self.said = None  # The end of the CLI's stderr, kept by the runner when it exited non-zero.
        self.known = False
        self.runner_gone = False

    def finished(self):
        """Whether the runner has written how the CLI ended."""
        if not self.known:
            record = _read_record(self.call.directory / 'exit.json')
            if record is not None and (record.get('returncode') is None or type(record.get('returncode')) is int):
                self.known, self.returncode, self.ended = True, record.get('returncode'), record.get('ended')
                self.said = record['said'] if isinstance(record.get('said'), str) and record['said'] else None
        if self.popen is not None and self.popen.poll() is not None:
            self.runner_gone = True
        return self.known

    def lost(self):
        """The runner is gone without writing how the CLI ended: that can no longer be known."""
        return not self.finished() and self.runner_gone and not self.finished()

    async def wait(self):
        while not self.finished():
            gone = (self.popen.poll() is not None) if self.popen is not None else not _pid_exists(self.runner['pid'])
            if gone and not _pid_exists(self.pid):
                break
            await asyncio.sleep(0.05)
        return self.returncode


# Runners this host started and let run on when it stopped following their
# calls: kept so they are reaped when they end, not left as zombies.
_DETACHED_RUNNERS = []


def _reap_detached():
    _DETACHED_RUNNERS[:] = [popen for popen in _DETACHED_RUNNERS if popen.poll() is None]


def _private_directory(directory):
    directory = Path(directory)
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
        raise ValueError('native call directory must be private')
    return directory


async def _launch(call, command, cwd, environment, prompt, deadline):
    """Start the runner and wait until it has started the CLI; a _Launched for it."""
    _reap_detached()
    directory = call.directory
    descriptor = os.open(directory / 'stdin', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'wb') as file:
        file.write(prompt.encode())
    os.close(os.open(directory / 'lease', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
    popen = subprocess.Popen(
        [sys.executable, '-I', '-B', str(_RUNNER), str(directory),
         '-' if deadline is None else repr(float(deadline)), repr(float(UNCLAIMED_CALL_SECONDS)), '--', *command],
        cwd=cwd, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    limit = time.monotonic() + _RUNNER_START_SECONDS
    while (started := _read_record(directory / 'started.json')) is None:
        if popen.poll() is not None or time.monotonic() >= limit:
            if (started := _read_record(directory / 'started.json')) is not None:
                break
            # Stopped before starting the CLI (it writes started.json right after).
            popen.kill()
            await asyncio.to_thread(popen.wait)
            raise OSError('native_runner_failed')
        await asyncio.sleep(0.01)
    runner = started.get('runner') if isinstance(started.get('runner'), dict) else {}
    if started.get('error') is not None:
        await asyncio.to_thread(popen.wait)
        raise FileNotFoundError('native_cli_not_started')
    cli = started.get('cli') if isinstance(started.get('cli'), dict) else {}
    if type(cli.get('pid')) is not int or cli['pid'] <= 1 or runner.get('pid') != popen.pid:
        raise OSError('native_runner_failed')
    # A start time the runner could not read leaves the call followable here, not after a restart.
    return _Launched(call, {'pid': cli['pid'], 'started': cli.get('started')},
                     {'pid': popen.pid, 'started': runner.get('started')}, popen)


def _owned_by_runner(directory):
    record = _read_record(Path(directory) / 'owned.json')
    processes = record.get('processes') if record is not None else None
    owned = {}
    if isinstance(processes, dict):
        for pid, started in processes.items():
            if isinstance(pid, str) and pid.isdigit() and int(pid) > 1 and isinstance(started, str):
                owned[int(pid)] = started
    return owned


def _inspect(directory):
    """(launch record, state) of a call another host launched; state 'running' or 'finished',
    or (None, reason) when it cannot be followed. Reads only."""
    directory = Path(directory)
    try:
        _private_directory(directory)
    except (OSError, ValueError):
        return None, 'record_missing'
    launch = _read_record(directory / 'launch.json')
    if launch is None:
        return None, 'record_unreadable'
    runner, cli = _identity(launch.get('runner')), _identity(launch.get('cli'))
    deadline = launch.get('deadline')
    if (launch.get('agent') not in {'claude', 'codex'} or runner is None or cli is None
            or launch.get('permission') not in _PERMISSIONS or type(launch.get('structured')) is not bool
            or not (deadline is None or type(deadline) in (int, float) and math.isfinite(deadline))
            or type(launch.get('launched_at')) not in (int, float)
            or not (launch.get('session_id') is None or isinstance(launch['session_id'], str))
            or not (launch.get('receipt_path') is None or isinstance(launch['receipt_path'], str))
            or not (launch.get('codex') is None or isinstance(launch['codex'], dict))):
        return None, 'record_invalid'
    exit_path = directory / 'exit.json'
    state = None
    if os.path.lexists(exit_path):
        ended = _read_record(exit_path)
        if ended is None:
            return None, 'exit_unreadable'
        if ended.get('ended') not in {None, 'deadline'}:
            return None, 'ended_' + str(ended.get('ended'))
        state = 'finished'
    else:
        try:
            table = _processes()
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return None, 'inspection_failed'
        if _alive(table, runner):
            state = 'running'
        elif (ended := _read_record(exit_path)) is not None and ended.get('ended') in {None, 'deadline'}:
            state = 'finished'
        else:
            # A PID now someone else's, a reboot, or a runner that was killed.
            return None, 'process_gone'
    try:
        output = os.lstat(directory / 'output')
    except OSError:
        return None, 'output_missing'
    if not stat.S_ISREG(output.st_mode):
        return None, 'output_missing'
    read = _read_record(directory / 'read.json')
    delivered = read.get('delivered') if read is not None else 0
    if type(delivered) is not int or not 0 <= delivered <= output.st_size:
        return None, 'output_truncated'
    if launch.get('receipt_path') is not None:
        try:
            if not stat.S_ISREG(os.lstat(launch['receipt_path']).st_mode):
                return None, 'receipt_missing'
        except OSError:
            return None, 'receipt_missing'
    return {**launch, 'runner': runner, 'cli': cli, 'delivered': delivered}, state


def inspect_native_call(directory):
    """'running' or 'finished' for a recorded call a new host can follow; None otherwise. Reads only."""
    launch, state = _inspect(directory)
    return state if launch is not None else None


def native_call_problem(directory):
    """Why a recorded call cannot be followed, or None when it can."""
    launch, state = _inspect(directory)
    return state if launch is None else None


def end_native_call(directory):
    """End what a recorded call that will not be followed left running; True while any of it is alive.

    Only processes still the ones recorded (the same start time) are ended: a
    PID the system has since given to another program is left alone.
    """
    directory = Path(directory)
    identities = []
    for name in ('launch.json', 'started.json'):
        record = _read_record(directory / name)
        if record is not None:
            identities += [identity for key in ('cli', 'runner') if (identity := _identity(record.get(key)))]
    owned = _owned_by_runner(directory)
    if not identities and not owned:
        return False
    table = _processes()
    alive = False
    for identity in identities:
        if _alive(table, identity):
            alive = True
            try:
                if table[identity['pid']][1] == identity['pid']:
                    os.killpg(identity['pid'], signal.SIGKILL)
                else:
                    os.kill(identity['pid'], signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    for pid, started in owned.items():
        if _alive(table, {'pid': pid, 'started': started}):
            alive = True
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    return alive


def remove_native_call(directory):
    """Delete a call's records once nothing of it runs."""
    shutil.rmtree(directory, ignore_errors=True)


async def _follow(agent, call, launched, stream, *, permission, session_id, response_schema, receipt,
                  receipt_path, remaining, owned, replay_until, auth_method, duration, codex, ephemeral,
                  cancelled=None):
    """Read a launched call's output to its end and return what invoke_native returns.

    Lines a previous host already delivered (up to replay_until) are read again
    to rebuild the parser and the receipt, without telling on_activity again.
    Cancellation ends the call unless call.detach() was asked for; then the
    call keeps running and CancelledError carries native_detached.
    """
    receipt_diagnostics = _ClaudeReceiptDiagnostics(response_schema) if agent == 'claude' else None
    callback = stream.callback
    lease = call.directory / 'lease'
    delivered = {'offset': replay_until, 'saved': replay_until}
    tasks = []
    exit_code = None
    cancelled_error = None
    cleanup_confirmed = False
    owned.setdefault(launched.pid, launched.cli['started'])
    if launched.runner.get('started') is not None:
        owned.setdefault(launched.runner['pid'], launched.runner['started'])

    async def record(channel, raw, *, rejected=False):
        # The whole call is recorded, however long: recovery later reads
        # this receipt to its end, and a cut receipt could not prove it.
        if receipt:
            evidence = (_protocol_diagnostic(raw, stream.ignored) if rejected else
                        _receipt_event(agent, raw, format_tool_ids=stream.format_tools))
            diagnostics = (receipt_diagnostics.observe(raw, stream)
                           if receipt_diagnostics is not None and not rejected else [])
            rows = []
            if evidence is not None:
                row = {'channel': channel, 'data': evidence}
                if diagnostics:
                    row['diagnostics'] = diagnostics
                rows.append(row)
            elif diagnostics:
                rows.append({'channel': 'diagnostic', 'data': diagnostics})
            for row in rows:
                receipt.write(json.dumps(row, ensure_ascii=False).encode() + b'\n')
            receipt.flush()

    async def consume(raw, end):
        # A line a previous host already showed is shown once.
        stream.callback = callback if end > replay_until else None
        try:
            await record('stdout', raw)
            await stream.consume(raw)
            if stream.ignored or stream.failure:
                await record('stdout', raw, rejected=True)
        finally:
            stream.callback = callback
        delivered['offset'] = max(delivered['offset'], end)
        if stream.failure:
            raise RuntimeError(stream.failure)

    def save_delivered():
        if not ephemeral and delivered['offset'] > delivered['saved']:
            try:
                _write_record(call.directory / 'read.json', {'delivered': delivered['offset']})
                delivered['saved'] = delivered['offset']
            except OSError:
                pass

    async def stdout():
        # A protocol line of any length is read whole, as adapters.read_lines reads a pipe.
        descriptor = os.open(call.directory / 'output', os.O_RDONLY | os.O_NOFOLLOW)
        try:
            offset, pending, delay = 0, bytearray(), _OUTPUT_POLL_SECONDS[0]
            while True:
                ended = launched.finished()  # Before reading: what the CLI wrote before it ended is there.
                chunk = os.pread(descriptor, adapters._READ_CHUNK, offset)
                if chunk:
                    base, offset, start = offset, offset + len(chunk), 0
                    while (end := chunk.find(b'\n', start)) != -1:
                        pending += chunk[start:end + 1]
                        line = bytes(pending)
                        pending.clear()
                        await consume(line, base + end + 1)
                        start = end + 1
                    pending += chunk[start:]
                    save_delivered()
                    delay = _OUTPUT_POLL_SECONDS[0]
                    await asyncio.sleep(0)
                    continue
                if ended:
                    break
                if launched.lost():
                    raise RuntimeError('native_runner_lost')
                await asyncio.sleep(delay)
                delay = min(delay * 2, _OUTPUT_POLL_SECONDS[1])
            if pending:
                await consume(bytes(pending), offset)
                save_delivered()
        finally:
            save_delivered()
            os.close(descriptor)

    async def track():
        watch = _ProcessWatch()
        touched = None
        while not launched.finished():
            table = await asyncio.to_thread(watch.table)
            _remember(launched.pid, owned, table)
            if launched.popen is None and not _alive(table, launched.runner):
                launched.runner_gone = True
            now = time.monotonic()
            if touched is None or now - touched >= _LEASE_SECONDS:
                touched = now
                try:
                    os.utime(lease)
                except OSError:
                    pass
            await asyncio.sleep(0.1)

    async def watch_tools():
        watch = _StuckTools(launched.pid)
        while not launched.finished():
            await asyncio.sleep(STUCK_TOOL_POLL_SECONDS)
            try:
                ended = await asyncio.to_thread(watch.check)
            except (OSError, subprocess.SubprocessError, RuntimeError):
                continue  # inspection failed this time; look again later
            for idle in ended:
                event = {'type': 'native_tool_interrupted', 'reason': 'idle', 'idle_seconds': idle}
                if stream.callback is not None:
                    returned = stream.callback(dict(event))
                    if inspect.isawaitable(returned):
                        await returned

    try:
        if cancelled is not None:
            raise cancelled  # Cancelled as it launched: ended, or let run on, as for any cancellation.
        reader = asyncio.create_task(stdout())
        tasks = [reader]
        tracker = asyncio.create_task(track())
        watcher = asyncio.create_task(watch_tools())

        async def collect():
            await reader
            if launched.ended == 'deadline':
                raise asyncio.TimeoutError
            if launched.ended is not None:
                raise RuntimeError('native_call_ended')  # Ended by something other than the CLI itself.
            return launched.returncode

        try:
            exit_code = await asyncio.wait_for(collect(), timeout=remaining)
            result = stream.result(exit_code, session_id)
            if result.get('status') != 'completed' and launched.said and not result.get('provider_said'):
                # The CLI's own words for why it gave up; the room shows them as that partner's message.
                result['provider_said'] = launched.said
        except asyncio.TimeoutError:
            # An interrupted process may have acted before its next event was
            # flushed. Absence of a tool event cannot prove an effect-free turn.
            stream.possible_effects = True
            result = {'session_id': stream.session_id or session_id, 'text': '', 'usage': None,
                      'events': stream.events, 'status': 'timeout', 'failure_code': 'deadline_exceeded'}
        except (OSError, RuntimeError, ValueError):
            stream.possible_effects = True
            result = {'session_id': stream.session_id or session_id, 'text': '', 'usage': None,
                      'events': stream.events, 'status': 'failed',
                      'failure_code': stream.failure or 'native_process_or_protocol_failure'}
        finally:
            tracker.cancel()
            watcher.cancel()
            await asyncio.gather(tracker, watcher, return_exceptions=True)
    except asyncio.CancelledError as error:
        cancelled_error = error
        raise
    finally:
        if cancelled_error is not None and call.detach_requested and not ephemeral:
            # The host is stopping, not the user: the call carries on for the next host.
            for task in tasks:
                task.cancel()
            settled = asyncio.gather(*tasks, return_exceptions=True)
            while not settled.done():
                try:
                    await asyncio.shield(settled)
                except asyncio.CancelledError:
                    pass
            if receipt:
                receipt.close()
            if launched.popen is not None and launched.popen.poll() is None:
                _DETACHED_RUNNERS.append(launched.popen)
            call.following = False
            cancelled_error.native_detached = True
            raise cancelled_error
        call.following = False
        cleanup = asyncio.create_task(_cleanup(launched, owned))
        cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
        cleanup_confirmed = cleanup.result()
        for task in tasks:
            task.cancel()
        settled = asyncio.gather(*tasks, return_exceptions=True)
        while not settled.done():
            try:
                await asyncio.shield(settled)
            except asyncio.CancelledError:
                cancelled = True
        if launched.popen is not None:
            launched.popen.poll()
        if receipt:
            receipt.close()
        if ephemeral:
            remove_native_call(call.directory)
        if cancelled or cancelled_error is not None:
            error = cancelled_error or asyncio.CancelledError()
            error.native_execution = {'agent': agent, 'permission': permission,
                'tool_calls': stream.calls, 'tool_results': stream.results,
                'side_effects_possible': True, 'cleanup_confirmed': cleanup_confirmed,
                'exit_code': launched.returncode, 'receipt_path': receipt_path}
            raise error
    if agent == 'codex' and response_schema is not None and exit_code == 0 and cleanup_confirmed:
        result = stream.result(exit_code, session_id, allow_codex_nonterminal_diagnostics=True)
    result['native_execution'] = {'agent': agent, 'permission': permission,
        'auth_method': auth_method,
        'tool_calls': stream.calls, 'tool_results': stream.results,
        'side_effects_possible': stream.possible_effects, 'cleanup_confirmed': cleanup_confirmed,
        'exit_code': exit_code, 'receipt_path': receipt_path,
        'duration_seconds': round(duration(), 3)}
    if result.get('failure_code') == 'subscription_limit_reached':
        result['native_execution']['failure_diagnostic'] = {
            'phase': 'prompt', 'reason': 'provider_quota_exhausted', 'prompt_sent': True}
    elif result.get('failure_code') == 'native_provider_error' and stream.server_fault is not None:
        result['native_execution']['failure_diagnostic'] = {
            'phase': 'prompt', 'reason': 'provider_error', 'prompt_sent': True, **stream.server_fault}
    result['cleanup_confirmed'] = cleanup_confirmed
    if not cleanup_confirmed:
        result.update(status='failed', failure_code='native_cleanup_unconfirmed')
    if agent == 'codex' and result.get('status') == 'completed' and codex is not None:
        result.update(await asyncio.to_thread(_codex_context, codex['home'], session_id, result.get('session_id'),
                                              codex['rollout'], codex['before']))
    return result


async def resume_native(call: NativeCall, *, on_activity=None) -> dict:
    """Follow a call an earlier host launched to the result invoke_native would have returned.

    Raises NativeCallLost, with nothing changed, when the call cannot be
    followed: its records are missing, unreadable or of another version, its
    runner is gone without writing how the CLI ended (a reboot, a kill), a
    recorded PID now belongs to another program, or its output is gone or
    shorter than what was already read. The caller then treats the call as
    cut off. Otherwise the same as invoke_native from launch on: cancellation
    ends the call unless detach() was asked for.
    """
    launch, state = _inspect(call.directory)
    if launch is None:
        raise NativeCallLost(state)
    agent = launch['agent']
    response_schema = launch.get('response_schema') if isinstance(launch.get('response_schema'), dict) else None
    if launch['structured'] and response_schema is None:
        raise NativeCallLost('record_invalid')
    codex = launch.get('codex')
    if codex is not None:
        before = codex.get('before')
        codex = {'home': Path(codex['home']) if isinstance(codex.get('home'), str) else None,
                 'rollout': Path(codex['rollout']) if isinstance(codex.get('rollout'), str) else None,
                 'before': tuple(before) if isinstance(before, list) else None}
        if codex['home'] is None:
            codex = None
    receipt = None
    if launch['receipt_path'] is not None:
        try:
            # Written again from the start as the output is read again.
            descriptor = os.open(launch['receipt_path'], os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW)
        except OSError:
            raise NativeCallLost('receipt_missing') from None
        receipt = os.fdopen(descriptor, 'wb')
    stream = _Stream(agent, launch['structured'], on_activity, expected_session=launch['session_id'])
    launched = _Launched(call, launch['cli'], launch['runner'])
    owned = {**_owned_by_runner(call.directory), launch['cli']['pid']: launch['cli']['started'],
             launch['runner']['pid']: launch['runner']['started']}
    deadline = launch['deadline']
    launched_at = launch['launched_at']
    call.following = True
    return await _follow(agent, call, launched, stream, permission=launch['permission'],
                         session_id=launch['session_id'], response_schema=response_schema, receipt=receipt,
                         receipt_path=launch['receipt_path'],
                         remaining=None if deadline is None else max(0.0, deadline - time.time()),
                         owned=owned, replay_until=launch['delivered'], auth_method=launch.get('auth_method'),
                         duration=lambda: time.time() - launched_at, codex=codex, ephemeral=False)


async def invoke_native(agent: str, prompt: str, cwd: Path, session_id: str | None = None,
                        timeout: float | None = None, *, permission='read_only',
                        response_schema: dict | None = None, runtime_settings: dict | None = None,
                        on_activity=None, receipt_dir: Path | None = None,
                        progress_file: Path | None = None, on_process=None,
                        user_language: str | None = None, durable: NativeCall | None = None,
                        context_file: Path | None = None, earlier_session_log: Path | None = None) -> dict:
    """Run one cancellable native turn; no implicit time or turn-count budget.

    Cancellation raises CancelledError *after* owned cleanup. Other failures
    return a sanitized receipt; tool activity makes side effects possible even
    if a quota failure or invalid final response follows. Callers must never
    blindly replay such a failed turn.

    A tool that fails is the model's to handle, however often it repeats:
    the host never ends a turn for that, as the native tool itself would not.
    Nor does it end one for an event, block or tool it does not recognize, or
    for a receipt that has grown past its cap: those are skipped and noted.
    Under full access the CLI gets the host's environment, as in a terminal,
    minus what would select another account (see adapters._environment).

    on_process receives the launched process ID at once, so a host that is
    killed during the turn can find and end that process when it starts again.

    context_file is the call's complete context, which the prompt names: its
    path goes into BEANEST_CONTEXT_FILE, and its directory is made readable
    (see native_command).

    earlier_session_log is the log of the session a milestone ended, which the
    prompt names too; for Claude Code its folder is made readable the same way.
    Codex, Kimi and dsh are given only the path in the prompt, as for the
    context file.
    """
    if agent == 'kimi':
        from .kimi_acp import invoke_native as invoke_kimi
        return await invoke_kimi(prompt, cwd, session_id, timeout, permission=permission,
                                 response_schema=response_schema, runtime_settings=runtime_settings,
                                 on_activity=on_activity, receipt_dir=receipt_dir,
                                 progress_file=progress_file, on_process=on_process,
                                 sandbox=True, context_file=context_file)
    if agent == 'dsh':
        from .dsh_acp import invoke_native as invoke_dsh
        # dsh enforces its own sandbox per permission mode; no extra wrapper.
        return await invoke_dsh(prompt, cwd, session_id, timeout, permission=permission,
                                response_schema=response_schema, runtime_settings=runtime_settings,
                                on_activity=on_activity, receipt_dir=receipt_dir,
                                progress_file=progress_file, on_process=on_process,
                                context_file=context_file)

    def not_started(error, cleanup_confirmed):
        error.native_execution = {'agent': agent, 'permission': permission,
            'never_started': True, 'tool_calls': 0, 'tool_results': 0,
            'side_effects_possible': False, 'cleanup_confirmed': cleanup_confirmed,
            'exit_code': None, 'receipt_path': None}
    try:
        if timeout is not None and (type(timeout) not in (int, float)
                                   or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError('timeout must be positive or None')
        if not isinstance(prompt, str):
            raise ValueError('prompt must be text')
        cwd = Path(cwd).resolve(strict=True)
        if not cwd.is_dir():
            raise ValueError('cwd must be a directory')
        schema_json = adapters._object_text(response_schema) if response_schema is not None else None
        if schema_json is not None and (response_schema.get('type') != 'object'
                                        or len(schema_json.encode()) > 64 * 1024):
            raise ValueError('response schema must be a bounded object schema')
        # Validation has not launched either authentication or inference.
        native_command(agent, session_id, permission=permission, runtime_settings=runtime_settings,
                       user_language=user_language)
        if durable is not None:
            _private_directory(durable.directory)
            if any(os.path.lexists(durable.directory / name) for name in ('stdin', 'output', 'launch.json')):
                raise ValueError('a native call directory is used once')
    except BaseException as error:
        not_started(error, True)
        raise
    started = time.monotonic()
    status = None
    try:
        status = await asyncio.wait_for(adapters._subscription_status(agent, cwd), timeout=timeout)
        if not status.get('subscription_confirmed') or status.get('cleanup_confirmed') is not True:
            raise RuntimeError(f'{agent} subscription authentication is unconfirmed; inference refused')
    except BaseException as error:
        # The producer proves authentication-child cleanup. A cancelled await
        # alone never establishes that the status subprocess has exited.
        cause = error.__cause__ if isinstance(error, asyncio.TimeoutError) else None
        confirmed = (status.get('cleanup_confirmed') is True if status is not None else
                     getattr(error, 'cleanup_confirmed', False) is True
                     or isinstance(cause, asyncio.CancelledError) and getattr(cause, 'cleanup_confirmed', False) is True)
        not_started(error, confirmed)
        raise
    codex_home = rollout = rollout_before = None
    if agent == 'codex':
        # Where this resumed thread's rollout ends now: what the call appends after it
        # says whether Codex compacted the thread and how large its context became.
        try:
            codex_home = adapters.native_home('codex')
            rollout = session_context.codex_rollout(codex_home, session_id) if session_id else None
            rollout_before = session_context.mark(rollout)
        except OSError:
            rollout = rollout_before = None
    stream = _Stream(agent, response_schema is not None, on_activity, expected_session=session_id)
    ephemeral = durable is None
    call = durable
    launched = None
    receipt_path = None
    receipt = None
    try:
        if ephemeral:
            call = NativeCall(tempfile.mkdtemp(prefix='beanest-native-call-'))
        schema_path = None
        if schema_json is not None and agent == 'codex':
            path = call.directory / 'schema.json'
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, 'w') as file:
                file.write(schema_json)
            schema_path = str(path)
        # Claude Code refuses to start with a directory to add that is not there.
        readable = [Path(path).parent for path in (context_file, earlier_session_log)
                    if path is not None and agent == 'claude' and Path(path).parent.is_dir()]
        command = native_command(agent, session_id, permission=permission, schema_json=schema_json,
                                 schema_path=schema_path, runtime_settings=runtime_settings,
                                 user_language=user_language, readable_directories=list(dict.fromkeys(readable)))
        if receipt_dir is not None:
            directory = Path(receipt_dir)
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if directory.is_symlink() or directory.stat().st_mode & 0o077:
                raise ValueError('receipt directory must be private')
            path = directory / (str(uuid.uuid4()) + '.jsonl')
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            receipt = os.fdopen(descriptor, 'wb')
            receipt_path = str(path)
        environment = adapters._environment(inherit=permission == 'full_access')
        if agent == 'claude':
            environment.update(_CLAUDE_BASH_ENV)
        if progress_file is not None:
            environment[job_progress.ENVIRONMENT_VARIABLE] = str(progress_file)
        if context_file is not None:
            environment[job_progress.CONTEXT_ENVIRONMENT_VARIABLE] = str(context_file)
        deadline = None if timeout is None else time.time() + max(0.0, timeout - (time.monotonic() - started))
        # Launching cannot be cut off halfway: once the runner may have started
        # the CLI, the CLI is known here and ended below like any other.
        launched, interrupted = await _settle_cleanup(_launch(call, command, cwd, environment, prompt, deadline))
        if not ephemeral and launched.cli['started'] is not None and launched.runner['started'] is not None:
            _write_record(call.directory / 'launch.json', {
                'agent': agent, 'permission': permission, 'session_id': session_id,
                'structured': response_schema is not None, 'response_schema': response_schema,
                'receipt_path': receipt_path, 'auth_method': status.get('authMethod'),
                'launched_at': time.time() - (time.monotonic() - started), 'deadline': deadline,
                'codex': ({'home': str(codex_home), 'rollout': str(rollout) if rollout is not None else None,
                           'before': list(rollout_before) if rollout_before is not None else None}
                          if codex_home is not None else None),
                'runner': launched.runner, 'cli': launched.cli})
            call.following = True
        if on_process is not None:
            on_process(launched.pid)
        if interrupted:
            raise asyncio.CancelledError()
    except BaseException as error:
        if launched is None:
            if receipt:
                receipt.close()
            if ephemeral and call is not None:
                remove_native_call(call.directory)
            raise
        if not isinstance(error, asyncio.CancelledError):
            raise
        # Cancelled as the CLI started: ended below, unless the host is letting it run on.
        cancelled = error
    else:
        cancelled = None
    remaining = None if timeout is None else max(0, timeout - (time.monotonic() - started))

    return await _follow(agent, call, launched, stream, permission=permission, session_id=session_id,
                         response_schema=response_schema, receipt=receipt, receipt_path=receipt_path,
                         remaining=remaining, owned={}, replay_until=0,
                         auth_method=status.get('authMethod'), duration=lambda: time.monotonic() - started,
                         codex={'home': codex_home, 'rollout': rollout, 'before': rollout_before}
                         if codex_home is not None else None, ephemeral=ephemeral, cancelled=cancelled)


def _codex_context(home, resumed, session_id, rollout, before):
    """context_compacted and context_tokens of one finished Codex call, from its rollout; {} when unknown.

    A new thread's rollout is read whole; a resumed one only past where it
    ended before the call. A resumed thread whose rollout was not found then
    stays unknown.
    """
    try:
        if resumed:
            if rollout is None or before is None or session_id != resumed:
                return {}
            facts = session_context.codex_turn(rollout, before)
        else:
            facts = session_context.codex_turn(session_context.codex_rollout(home, session_id), None)
    except (OSError, ValueError):
        return {}
    if facts is None:
        return {}
    return {'context_compacted': facts['compacted'],
            **({'context_tokens': facts['context_tokens']} if facts['context_tokens'] is not None else {})}
