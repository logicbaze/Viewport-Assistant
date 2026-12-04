#!/usr/bin/env python3
"""Claude Agent SDK bridge for Viewport Assistant.

The process speaks the small newline-delimited JSON RPC dialect used by the
add-on.  Claude itself only receives two in-process MCP tools.  Their work is
sent back to Blender, where scene reads and reviewed Python execution happen.
"""

import argparse
import asyncio
from datetime import datetime
import json
import mimetypes
import os
from pathlib import Path
import re
import sys
import time
import uuid

try:
    from .protocol import INSTRUCTIONS, TOOLS
except ImportError:  # Executed directly by protocol.ClaudeClient.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from protocol import INSTRUCTIONS, TOOLS


QUOTA_UNAVAILABLE = (
    'Claude has not reported plan usage yet. It updates after each reply.'
)
MCP_SERVER = 'blender'
TOOL_NAMES = ('blender_scene', 'blender_python', 'blender_ask_user')
# Claude Code's own Read tool, so attachments open exactly as in the CLI. A
# PreToolUse hook limits it to files the user attached in Blender.
READ_TOOL = 'Read'
TOOL_ACTIVITY = {'blender_scene': 'Reading the scene',
                 'blender_python': 'Writing a scene action',
                 'blender_ask_user': 'Writing a question',
                 READ_TOOL: 'Reading an attachment'}
ATTACHMENT_INSTRUCTIONS = '''
Attached files: the user can attach files in Blender; their paths are listed in
the prompt. This is the one exception to the tool rule above: open attachments
with the Read tool, as Claude Code does (text and code, PNG/JPEG/GIF/WebP images,
PDFs with pages for long ones, Jupyter notebooks). Read works only on attached
files. Formats Read cannot open, such as audio, video, 3D models and .blend
files, are assets: use their paths in blender_python, for example to import them
or add them to the timeline.
'''
MAX_ATTACHMENTS = 20
# Claude's named plan windows -> (bucket, label, period, minutes) in the panel's
# Codex-shaped quota payload. Unknown windows are skipped, never guessed.
WINDOWS = {'five_hour': ('claude', 'Claude', 'primary', 300),
           'seven_day': ('claude', 'Claude', 'secondary', 10080),
           'seven_day_opus': ('claude_opus', 'Opus', 'primary', 10080),
           'seven_day_sonnet': ('claude_sonnet', 'Sonnet', 'primary', 10080)}
USAGE_REFRESH_SECONDS = 10


def _safe_error(exc):
    """Keep diagnostics useful without echoing credentials or account emails."""
    text = str(exc).replace('\n', ' ').strip() or type(exc).__name__
    text = re.sub(r'\b[^\s@]+@[^\s@]+\.[^\s@]+\b', '[account]', text)
    text = re.sub(r'(?i)(api[_ -]?key|token|authorization)\s*[:=]\s*\S+', r'\1=[redacted]', text)
    return text[:2000]


def _input_text(params):
    values = []
    for item in params.get('input') or []:
        if isinstance(item, dict) and item.get('type') == 'text':
            values.append(str(item.get('text', '')))
    return '\n\n'.join(value for value in values if value)


def _attachment_paths(params):
    """Absolute paths of existing files sent as localFile input items."""
    paths = []
    for item in params.get('input') or []:
        if isinstance(item, dict) and item.get('type') == 'localFile':
            path = os.path.realpath(os.path.expanduser(str(item.get('path') or '')))
            if os.path.isabs(path) and os.path.isfile(path) and path not in paths:
                paths.append(path)
    return paths[:MAX_ATTACHMENTS]


def _size(path):
    size = os.path.getsize(path)
    if size < 1024:
        return f'{size} bytes'
    if size < 1024**2:
        return f'{size/1024:.1f} KB'
    return f'{size/1024**2:.1f} MB'


def _attachment_note(paths):
    lines = ['Attached files (chosen by the user in Blender):']
    for path in paths:
        kind = mimetypes.guess_type(path)[0] or 'unknown type'
        lines.append(f'- {path} ({kind}, {_size(path)})')
    return '\n'.join(lines)


def _models_from_info(info):
    """Translate the SDK initialize catalog to the add-on's model/list shape."""
    rows = []
    for value in (info or {}).get('models') or []:
        if not isinstance(value, dict) or not value.get('value'):
            continue
        row = dict(model=str(value['value']),
                   displayName=str(value.get('displayName') or value['value']),
                   description=str(value.get('description') or ''), hidden=False)
        if value.get('resolvedModel'):
            row['resolvedModel'] = str(value['resolvedModel'])
        if value.get('supportedEffortLevels'):
            row['supportedEffortLevels'] = list(value['supportedEffortLevels'])
        rows.append(row)
    return rows


def _account_from_info(info):
    """Return only non-identifying account facts needed by the Blender UI."""
    account = (info or {}).get('account') or {}
    subscription = str(account.get('subscriptionType') or '').strip()
    plan = re.sub(r'^claude\s+', '', subscription, flags=re.IGNORECASE).lower()
    if not account:
        return None
    return dict(type='claude.ai', planType=plan, provider=account.get('apiProvider', ''))


def _token_count(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def normalize_usage(usage, model_usage=None, cumulative=None):
    """Map real SDK token counts into the app-server-shaped usage payload."""
    usage = usage if isinstance(usage, dict) else {}
    cached = (_token_count(usage.get('cache_read_input_tokens')) +
              _token_count(usage.get('cache_creation_input_tokens')))
    last = dict(inputTokens=_token_count(usage.get('input_tokens')),
                cachedInputTokens=cached,
                outputTokens=_token_count(usage.get('output_tokens')))
    last['totalTokens'] = last['inputTokens'] + last['cachedInputTokens'] + last['outputTokens']
    old = (cumulative or {}).get('total') or {}
    total = {key: _token_count(old.get(key)) + last[key]
             for key in ('inputTokens', 'cachedInputTokens', 'outputTokens', 'totalTokens')}
    result = dict(total=total, last=last, lastLabel='Last turn tokens',
                  totalLabel='Connection tokens used')
    windows = []
    for value in (model_usage or {}).values():
        if isinstance(value, dict) and value.get('contextWindow'):
            windows.append(_token_count(value['contextWindow']))
    if windows:
        result['modelContextWindow'] = max(windows)
    return result


def _epoch(value):
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(datetime.fromisoformat(str(value)).timestamp())
    except (TypeError, ValueError):
        return None


def _window(utilization, resets, minutes, scale):
    try:
        used = round(float(utilization) * scale, 1)
    except (TypeError, ValueError):
        return None
    return dict(usedPercent=max(0, min(100, used)), windowDurationMins=minutes,
                resetsAt=_epoch(resets))


def rate_buckets(windows, scale):
    """Group Claude plan windows into the add-on's rateLimitsByLimitId shape.

    Rate-limit events report utilization as a 0-1 fraction (scale 100);
    get_usage reports percentages (scale 1).
    """
    buckets = {}
    for key, value in (windows or {}).items():
        if key not in WINDOWS or not isinstance(value, dict):
            continue
        bucket_id, name, period, minutes = WINDOWS[key]
        window = _window(value.get('utilization'),
                         value.get('resetsAt', value.get('resets_at')), minutes, scale)
        if window:
            bucket = buckets.setdefault(bucket_id, dict(limitId=bucket_id, limitName=name))
            bucket[period] = window
    return buckets


def usage_buckets(report):
    """Read the plan meters from the CLI's get_usage reply (the data behind /usage)."""
    limits = (report or {}).get('rate_limits') or {}
    buckets = rate_buckets(limits, 1)
    names = {bucket['limitName'] for bucket in buckets.values()}
    for row in limits.get('model_scoped') or []:
        name = str((row or {}).get('display_name') or '').strip()
        window = _window((row or {}).get('utilization'), (row or {}).get('resets_at'), 10080, 1)
        if name and window and name not in names:
            bucket_id = 'claude_'+re.sub(r'\W+', '_', name.lower())
            buckets[bucket_id] = dict(limitId=bucket_id, limitName=name, primary=window)
    return buckets


def _tool_reply(result, error=None):
    if error:
        return {'content': [{'type': 'text', 'text': _safe_error(error)}], 'isError': True}
    result = result if isinstance(result, dict) else {}
    texts = []
    for item in result.get('contentItems') or []:
        if isinstance(item, dict) and item.get('type') == 'inputText':
            texts.append(str(item.get('text', '')))
    text = '\n'.join(texts)[:50000] or 'Blender returned no output.'
    return {'content': [{'type': 'text', 'text': text}],
            'isError': not bool(result.get('success'))}


class ClaudeWorker:
    def __init__(self, claude, cwd, stdin=None, stdout=None, sdk=None):
        self.claude = str(claude)
        self.cwd = str(cwd)
        self.stdin = stdin or sys.stdin
        self.stdout = stdout or sys.stdout
        self.sdk = sdk
        self.client = None
        self.server_info = {}
        self.models = []
        self.account = None
        self.thread_id = ''
        self.thread_opened = False
        self.selected_model = None
        self.active_turn = ''
        self.turn_task = None
        self.pending_steer = []
        self.stop_requested = False
        self.interrupt_task = None
        self.tool_waiters = {}
        self.tool_sequence = 0
        self.usage = {}
        self.rate_limits = {}
        self.usage_checked = 0
        self.usage_error = ''
        self.activity = ''
        self.attachments = set()
        self.current_item = None
        self.current_text = ''
        self.query_had_text = False
        self.closed = False
        self.write_lock = asyncio.Lock()
        # Held while the CLI client is swapped, so control requests such as
        # get_usage never go to a client that is being disconnected.
        self.client_lock = asyncio.Lock()

    def _load_sdk(self):
        if self.sdk is None:
            import claude_agent_sdk
            self.sdk = claude_agent_sdk
        return self.sdk

    async def emit(self, value):
        line = json.dumps(value, ensure_ascii=False, separators=(',', ':')) + '\n'
        async with self.write_lock:
            self.stdout.write(line)
            self.stdout.flush()

    async def result(self, rid, value):
        await self.emit({'id': rid, 'result': value})

    async def error(self, rid, message, code=-32000):
        await self.emit({'id': rid, 'error': {'code': code, 'message': str(message)[:2000]}})

    async def notify(self, method, params=None):
        await self.emit({'method': method, 'params': params or {}})

    def _make_tools(self):
        sdk = self._load_sdk()
        definitions = {entry['name']: entry for entry in TOOLS}

        @sdk.tool('blender_scene', definitions['blender_scene']['description'],
                  definitions['blender_scene']['inputSchema'])
        async def blender_scene(arguments):
            return await self._call_host_tool('blender_scene', arguments)

        @sdk.tool('blender_python', definitions['blender_python']['description'],
                  definitions['blender_python']['inputSchema'])
        async def blender_python(arguments):
            return await self._call_host_tool('blender_python', arguments)

        @sdk.tool('blender_ask_user', definitions['blender_ask_user']['description'],
                  definitions['blender_ask_user']['inputSchema'])
        async def blender_ask_user(arguments):
            return await self._call_host_tool('blender_ask_user', arguments)

        return [blender_scene, blender_python, blender_ask_user]

    async def _gate_read(self, hook_input, tool_use_id, context):
        """PreToolUse hook: Read may open only files the user attached."""
        path = str((hook_input.get('tool_input') or {}).get('file_path') or '')
        allowed = os.path.realpath(os.path.expanduser(path)) in self.attachments
        reason = ('Attached by the user in Blender.' if allowed else
                  'Only files the user attached in Blender can be read. Ask them to attach it.')
        return {'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                                       'permissionDecision': 'allow' if allowed else 'deny',
                                       'permissionDecisionReason': reason}}

    def _prompt_with_attachments(self, params):
        prompt = _input_text(params)
        paths = _attachment_paths(params)
        if not paths:
            return prompt
        self.attachments.update(paths)
        return '\n\n'.join(value for value in (prompt, _attachment_note(paths)) if value)

    async def _new_client(self, session_id=None, resume=None, model=None):
        sdk = self._load_sdk()
        mcp = sdk.create_sdk_mcp_server(MCP_SERVER, '1.0.0', self._make_tools())
        options = sdk.ClaudeAgentOptions(
            cli_path=self.claude,
            cwd=self.cwd,
            tools=[READ_TOOL],
            mcp_servers={MCP_SERVER: mcp},
            strict_mcp_config=True,
            allowed_tools=[f'mcp__{MCP_SERVER}__{name}' for name in TOOL_NAMES] + [READ_TOOL],
            hooks={'PreToolUse': [sdk.HookMatcher(matcher=READ_TOOL, hooks=[self._gate_read])]},
            permission_mode='dontAsk',
            setting_sources=[],
            skills=[],
            system_prompt=INSTRUCTIONS.replace('Codex', 'Claude') + ATTACHMENT_INSTRUCTIONS,
            include_partial_messages=True,
            verbatim_prompts=True,
            session_id=session_id,
            resume=resume,
            model=model,
        )
        client = sdk.ClaudeSDKClient(options=options)
        await client.connect()
        info = await client.get_server_info() or {}
        self.server_info = info
        self.models = _models_from_info(info)
        self.account = _account_from_info(info)
        return client

    async def _replace_client(self, session_id=None, resume=None, model=None):
        if self.turn_task and not self.turn_task.done():
            raise RuntimeError('Cannot change conversations during an active turn.')
        async with self.client_lock:
            old, self.client = self.client, None
            if old:
                await old.disconnect()
            self.client = await self._new_client(session_id=session_id, resume=resume, model=model)

    async def initialize(self):
        if self.client:
            return
        self.thread_id = str(uuid.uuid4())
        await self._replace_client(session_id=self.thread_id)

    async def _set_activity(self, activity):
        """Tell Blender what the running turn is doing, only when it changes."""
        if not self.active_turn or activity == self.activity:
            return
        self.activity = activity
        await self.notify('assistant/activity', {'threadId': self.thread_id,
            'turnId': self.active_turn, 'activity': activity})

    async def _refresh_usage(self):
        """Fetch plan meters through the CLI's get_usage control request.

        It backs Claude Code's /usage and needs no model call. The SDK has no
        public wrapper yet, so a missing method falls back to rate-limit events.
        """
        async with self.client_lock:
            send = getattr(getattr(self.client, '_query', None), '_send_control_request', None)
            if not send or time.monotonic() - self.usage_checked < USAGE_REFRESH_SECONDS:
                return
            self.usage_checked = time.monotonic()
            try:
                report = await asyncio.wait_for(send({'subtype': 'get_usage'}), timeout=15)
            except Exception as exc:
                self.usage_checked = 0
                self.usage_error = 'Claude plan usage could not be read: '+_safe_error(exc)
                return
        report = report if isinstance(report, dict) else {}
        buckets = usage_buckets(report)
        if buckets:
            self.rate_limits = buckets
            self.usage_error = ''
        elif report.get('rate_limits_available') is False:
            self.usage_error = 'Plan usage limits apply to Claude subscription sign-ins only.'

    async def _call_host_tool(self, name, arguments):
        if not self.active_turn:
            return {'content': [{'type': 'text', 'text': 'No active Blender turn.'}],
                    'isError': True}
        if name == 'blender_scene':
            await self._set_activity(TOOL_ACTIVITY[name])
        self.tool_sequence += 1
        rid = f'claude-tool-{self.tool_sequence}-{uuid.uuid4().hex[:8]}'
        future = asyncio.get_running_loop().create_future()
        self.tool_waiters[rid] = (future, self.active_turn)
        await self.emit({'id': rid, 'method': 'item/tool/call', 'params': {
            'threadId': self.thread_id, 'turnId': self.active_turn,
            'callId': rid, 'tool': name,
            'arguments': arguments if isinstance(arguments, dict) else {}}})
        try:
            result, error = await future
            return _tool_reply(result, error)
        except asyncio.CancelledError:
            return {'content': [{'type': 'text', 'text': 'The Blender action was cancelled.'}],
                    'isError': True}
        finally:
            self.tool_waiters.pop(rid, None)
            await self._set_activity('Thinking')

    def _cancel_turn_tools(self, turn_id, message):
        for future, owner in list(self.tool_waiters.values()):
            if owner == turn_id and not future.done():
                future.set_result((None, {'message': message}))

    async def _interrupt(self):
        if not self.client:
            return
        try:
            await asyncio.wait_for(self.client.interrupt(), timeout=15)
        except Exception as exc:
            await self.notify('error', {'error': {'message': 'Claude interrupt: '+_safe_error(exc)}})

    async def _accept_host_response(self, message):
        waiter = self.tool_waiters.get(message.get('id'))
        if not waiter or waiter[0].done():
            return
        waiter[0].set_result((message.get('result'), message.get('error')))

    async def _process_stream_event(self, message):
        event = getattr(message, 'event', {}) or {}
        kind = event.get('type')
        if kind == 'message_start':
            raw = event.get('message') or {}
            self.current_item = str(raw.get('id') or getattr(message, 'uuid', None) or uuid.uuid4())
            self.current_text = ''
            await self._set_activity('Thinking')
        elif kind == 'content_block_start':
            block = event.get('content_block') or {}
            if block.get('type') == 'text':
                await self._set_activity('Writing a reply')
            elif block.get('type') == 'tool_use':
                name = str(block.get('name') or '').rsplit('__', 1)[-1]
                await self._set_activity(TOOL_ACTIVITY.get(name, 'Using a tool'))
            elif 'thinking' in str(block.get('type')):
                await self._set_activity('Thinking')
        elif kind == 'content_block_delta':
            delta = event.get('delta') or {}
            if delta.get('type') != 'text_delta' or not delta.get('text'):
                return
            if not self.current_item:
                self.current_item = str(getattr(message, 'uuid', None) or uuid.uuid4())
            text = str(delta['text'])
            self.current_text += text
            self.query_had_text = True
            await self.notify('item/agentMessage/delta', {
                'threadId': self.thread_id, 'turnId': self.active_turn,
                'itemId': self.current_item, 'delta': text})

    async def _process_assistant(self, message):
        model = str(getattr(message, 'model', '') or '')
        if model:
            await self.notify('assistant/model/updated', {'model': model})
        texts = [str(getattr(block, 'text')) for block in getattr(message, 'content', [])
                 if type(block).__name__ == 'TextBlock' and getattr(block, 'text', None)]
        if not texts:
            self.current_item = None
            self.current_text = ''
            return
        text = ''.join(texts)
        item_id = self.current_item or str(getattr(message, 'message_id', None) or
                                           getattr(message, 'uuid', None) or uuid.uuid4())
        self.query_had_text = True
        await self.notify('item/completed', {'threadId': self.thread_id,
            'turnId': self.active_turn,
            'item': {'id': item_id, 'type': 'agentMessage', 'text': text}})
        self.current_item = None
        self.current_text = ''

    async def _process_rate_limit(self, message):
        info = getattr(message, 'rate_limit_info', None)
        if info is None:
            return
        # Current CLIs report every plan window under raw.unifiedWindows and
        # leave the top-level utilization empty.
        windows = dict((getattr(info, 'raw', None) or {}).get('unifiedWindows') or {})
        kind = getattr(info, 'rate_limit_type', None)
        if kind and kind not in windows and getattr(info, 'utilization', None) is not None:
            windows[kind] = dict(utilization=info.utilization,
                                 resetsAt=getattr(info, 'resets_at', None))
        for bucket_id, update in rate_buckets(windows, 100).items():
            self.rate_limits[bucket_id] = dict(self.rate_limits.get(bucket_id) or {}, **update)
            await self.notify('account/rateLimits/updated', {'rateLimits': update})

    async def _process_message(self, message):
        kind = type(message).__name__
        if kind == 'StreamEvent':
            await self._process_stream_event(message)
        elif kind == 'AssistantMessage':
            await self._process_assistant(message)
        elif kind == 'RateLimitEvent':
            await self._process_rate_limit(message)
        elif kind == 'SystemMessage' and getattr(message, 'subtype', '') == 'api_retry':
            await self._set_activity('Retrying the connection')

    async def _run_turn(self, prompt, turn_id):
        sdk = self._load_sdk()
        status, error = 'completed', None
        next_prompt = prompt
        try:
            while next_prompt is not None:
                self.query_had_text = False
                self.current_item = None
                self.current_text = ''
                await self.client.query(next_prompt)
                result_message = None
                async for message in self.client.receive_response():
                    await self._process_message(message)
                    if type(message).__name__ == 'ResultMessage':
                        result_message = message
                if result_message is not None:
                    if not self.query_had_text and getattr(result_message, 'result', None):
                        text = str(result_message.result)
                        item_id = str(getattr(result_message, 'uuid', None) or uuid.uuid4())
                        await self.notify('item/completed', {'threadId': self.thread_id,
                            'turnId': turn_id,
                            'item': {'id': item_id, 'type': 'agentMessage', 'text': text}})
                    self.usage = normalize_usage(getattr(result_message, 'usage', None),
                                                 getattr(result_message, 'model_usage', None),
                                                 self.usage)
                    await self.notify('thread/tokenUsage/updated', {
                        'threadId': self.thread_id, 'tokenUsage': self.usage})
                if self.pending_steer:
                    next_prompt = '\n\n'.join(self.pending_steer)
                    self.pending_steer.clear()
                    self.stop_requested = False
                    await self._set_activity('Reading your adjustment')
                    continue
                next_prompt = None
                if self.stop_requested or (result_message is not None and
                        getattr(result_message, 'terminal_reason', None) in
                        {'aborted_streaming', 'aborted_tools'}):
                    status = 'interrupted'
                elif result_message is not None and getattr(result_message, 'is_error', False):
                    status = 'failed'
                    details = getattr(result_message, 'errors', None) or getattr(result_message, 'result', None)
                    error = _safe_error(details or getattr(result_message, 'subtype', 'Claude turn failed'))
        except asyncio.CancelledError:
            status = 'interrupted'
        except Exception as exc:
            status, error = 'failed', _safe_error(exc)
        finally:
            self._cancel_turn_tools(turn_id, 'The Claude turn ended before this tool completed.')
            turn = {'id': turn_id, 'status': status}
            if error:
                turn['error'] = {'message': error}
            await self.notify('turn/completed', {'threadId': self.thread_id, 'turn': turn})
            self.active_turn = ''
            self.activity = ''
            self.turn_task = None
            self.pending_steer.clear()
            self.stop_requested = False

    async def _auth_fallback(self):
        try:
            process = await asyncio.create_subprocess_exec(
                self.claude, 'auth', 'status', stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL)
            output, _ = await asyncio.wait_for(process.communicate(), timeout=10)
            value = json.loads(output.decode('utf-8')) if process.returncode == 0 else {}
            if value.get('loggedIn'):
                plan = str(value.get('subscriptionType') or '').replace('Claude ', '').lower()
                return dict(type='claude.ai', planType=plan,
                            provider=value.get('apiProvider', ''))
        except Exception:
            pass
        return None

    def _resolved_model(self):
        chosen = self.selected_model or 'default'
        match = next((row for row in self.models if row['model'] == chosen), None)
        return (match or {}).get('resolvedModel') or chosen

    async def handle_request(self, message):
        rid, method = message.get('id'), message.get('method')
        params = message.get('params') or {}
        try:
            if method == 'initialize':
                await self.initialize()
                await self.result(rid, {'serverInfo': {'name': 'claude-agent-sdk-bridge',
                                                       'version': '1.0'}})
            elif method == 'account/read':
                await self.initialize()
                account = self.account or await self._auth_fallback()
                if not account:
                    raise RuntimeError('Claude is not signed in. Run: claude auth login')
                await self.result(rid, {'account': account})
            elif method == 'model/list':
                await self.initialize()
                start = max(0, int(params.get('cursor') or 0))
                limit = max(1, min(100, int(params.get('limit') or 100)))
                rows = self.models[start:start + limit]
                reply = {'data': rows}
                if start + limit < len(self.models):
                    reply['nextCursor'] = str(start + limit)
                await self.result(rid, reply)
            elif method == 'account/rateLimits/read':
                await self._refresh_usage()
                payload = {'rateLimitsByLimitId': dict(self.rate_limits)}
                if not self.rate_limits:
                    payload.update(rateLimits={},
                                   unavailableReason=self.usage_error or QUOTA_UNAVAILABLE)
                await self.result(rid, payload)
            elif method == 'thread/start':
                await self.initialize()
                if self.thread_opened:
                    self.thread_id = str(uuid.uuid4())
                    self.attachments.clear()
                    self.selected_model = params.get('model') or None
                    await self._replace_client(session_id=self.thread_id,
                                               model=self.selected_model)
                else:
                    self.selected_model = params.get('model') or None
                    if self.selected_model:
                        await self.client.set_model(self.selected_model)
                self.thread_opened = True
                self.usage = {}
                await self.result(rid, {'thread': {'id': self.thread_id},
                                        'model': self._resolved_model()})
            elif method == 'thread/resume':
                thread_id = str(params.get('threadId') or '')
                if not thread_id:
                    raise RuntimeError('No Claude conversation ID was supplied.')
                self.selected_model = params.get('model') or None
                try:
                    await self._replace_client(resume=thread_id, model=self.selected_model)
                except Exception as exc:
                    raise RuntimeError('No rollout found for Claude conversation: '+_safe_error(exc)) from exc
                self.thread_id = thread_id
                self.thread_opened = True
                self.usage = {}
                await self.result(rid, {'thread': {'id': self.thread_id},
                                        'model': self._resolved_model()})
            elif method == 'turn/start':
                if not self.thread_opened or params.get('threadId') != self.thread_id:
                    raise RuntimeError('The Claude conversation is not open.')
                if self.turn_task and not self.turn_task.done():
                    raise RuntimeError('A Claude turn is already running.')
                prompt = self._prompt_with_attachments(params)
                if not prompt:
                    raise RuntimeError('The prompt is empty.')
                model = params.get('model')
                if model and model != self.selected_model:
                    await self.client.set_model(model)
                    self.selected_model = model
                turn_id = str(uuid.uuid4())
                self.active_turn = turn_id
                self.activity = ''
                self.stop_requested = False
                self.pending_steer.clear()
                self.turn_task = asyncio.create_task(self._run_turn(prompt, turn_id))
                await self.result(rid, {'turn': {'id': turn_id}})
                await self.notify('turn/started', {'threadId': self.thread_id,
                                                   'turn': {'id': turn_id, 'status': 'inProgress'}})
            elif method == 'turn/steer':
                expected = str(params.get('expectedTurnId') or '')
                if not self.active_turn or expected != self.active_turn:
                    raise RuntimeError('No matching active Claude turn.')
                prompt = self._prompt_with_attachments(params)
                if not prompt:
                    raise RuntimeError('The adjustment is empty.')
                self.pending_steer.append(prompt)
                self._cancel_turn_tools(self.active_turn,
                    'Superseded by a user adjustment. Follow the revised request.')
                if not self.interrupt_task or self.interrupt_task.done():
                    self.interrupt_task = asyncio.create_task(self._interrupt())
                await self.result(rid, {'turnId': self.active_turn})
            elif method == 'turn/interrupt':
                expected = str(params.get('turnId') or '')
                if not self.active_turn or expected != self.active_turn:
                    raise RuntimeError('No matching active Claude turn.')
                self.stop_requested = True
                self.pending_steer.clear()
                self._cancel_turn_tools(self.active_turn, 'The user interrupted this action.')
                if not self.interrupt_task or self.interrupt_task.done():
                    self.interrupt_task = asyncio.create_task(self._interrupt())
                await self.result(rid, {})
            elif method == 'initialized' and rid is None:
                return
            else:
                await self.error(rid, 'Unsupported method: '+str(method), -32601)
        except Exception as exc:
            await self.error(rid, _safe_error(exc))

    async def close(self):
        self.closed = True
        if self.active_turn:
            self.stop_requested = True
            self._cancel_turn_tools(self.active_turn, 'The Blender connection closed.')
            try:
                await asyncio.wait_for(self.client.interrupt(), timeout=3)
            except Exception:
                pass
        if self.turn_task and not self.turn_task.done():
            self.turn_task.cancel()
        if self.client:
            try:
                await self.client.disconnect()
            except Exception:
                pass
            self.client = None

    async def serve(self):
        tasks = set()
        try:
            while not self.closed:
                line = await asyncio.to_thread(self.stdin.readline)
                if not line:
                    break
                try:
                    message = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if 'id' in message and 'method' not in message:
                    await self._accept_host_response(message)
                    continue
                task = asyncio.create_task(self.handle_request(message))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
        finally:
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await self.close()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Claude Agent SDK Blender bridge')
    parser.add_argument('--claude', required=True)
    parser.add_argument('--cwd', required=True)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        asyncio.run(ClaudeWorker(args.claude, args.cwd).serve())
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(_safe_error(exc), file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
