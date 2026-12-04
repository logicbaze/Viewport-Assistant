import asyncio
import importlib.util
import io
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest


PATH = Path(__file__).resolve().parents[1] / 'blender_assistant' / 'claude_worker.py'
spec = importlib.util.spec_from_file_location('claude_worker', PATH)
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


def message_type(name, **values):
    value = type(name, (), {})()
    for key, item in values.items():
        setattr(value, key, item)
    return value


class CaptureWorker(worker.ClaudeWorker):
    def __init__(self, sdk=None):
        super().__init__('/fake/claude', '/safe/workspace', stdout=io.StringIO(), sdk=sdk)
        self.sent = []

    async def emit(self, value):
        self.sent.append(value)


class ClaudeWorkerTests(unittest.TestCase):
    def test_catalog_and_account_are_from_initialize_without_identity(self):
        info = {
            'models': [{
                'value': 'sonnet', 'resolvedModel': 'claude-sonnet-current',
                'displayName': 'Sonnet', 'description': 'Efficient',
                'supportedEffortLevels': ['low', 'high']}],
            'account': {'email': 'secret@example.test', 'organization': 'Private',
                        'subscriptionType': 'Claude Max', 'apiProvider': 'firstParty'}}
        self.assertEqual(worker._models_from_info(info)[0]['model'], 'sonnet')
        self.assertEqual(worker._models_from_info(info)[0]['resolvedModel'],
                         'claude-sonnet-current')
        account = worker._account_from_info(info)
        self.assertEqual(account, {'type': 'claude.ai', 'planType': 'max',
                                   'provider': 'firstParty'})
        self.assertNotIn('secret@example.test', repr(account))

    def test_usage_is_real_and_accumulates_completed_turns(self):
        first = worker.normalize_usage({
            'input_tokens': 10, 'cache_read_input_tokens': 20,
            'cache_creation_input_tokens': 3, 'output_tokens': 4},
            {'model': {'contextWindow': 200000}})
        self.assertEqual(first['last']['totalTokens'], 37)
        self.assertEqual(first['total']['totalTokens'], 37)
        self.assertEqual(first['modelContextWindow'], 200000)
        self.assertEqual(first['lastLabel'], 'Last turn tokens')
        second = worker.normalize_usage({'input_tokens': 2, 'output_tokens': 1},
                                        cumulative=first)
        self.assertEqual(second['last']['totalTokens'], 3)
        self.assertEqual(second['total']['totalTokens'], 40)

    def test_tool_result_translation_preserves_decline(self):
        value = worker._tool_reply({
            'contentItems': [{'type': 'inputText', 'text': 'User declined.'}],
            'success': False})
        self.assertTrue(value['isError'])
        self.assertEqual(value['content'][0]['text'], 'User declined.')


class ClaudeWorkerAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_host_tool_round_trip(self):
        bridge = CaptureWorker()
        bridge.thread_id = 'thread'
        bridge.active_turn = 'turn'
        call = asyncio.create_task(bridge._call_host_tool(
            'blender_python', {'summary': 'Edit cube', 'code': 'print("ok")'}))
        await asyncio.sleep(0)
        request = bridge.sent[0]
        self.assertEqual(request['method'], 'item/tool/call')
        self.assertEqual(request['params']['threadId'], 'thread')
        await bridge._accept_host_response({
            'id': request['id'], 'result': {
                'contentItems': [{'type': 'inputText', 'text': 'ok'}], 'success': True}})
        self.assertEqual(await call, {
            'content': [{'type': 'text', 'text': 'ok'}], 'isError': False})

    async def test_stream_and_completed_message_share_item(self):
        bridge = CaptureWorker()
        bridge.thread_id = 'thread'
        bridge.active_turn = 'turn'
        await bridge._process_message(message_type(
            'StreamEvent', uuid='event', event={
                'type': 'message_start', 'message': {'id': 'assistant-item'}}))
        await bridge._process_message(message_type(
            'StreamEvent', uuid='event', event={
                'type': 'content_block_delta',
                'delta': {'type': 'text_delta', 'text': 'Hello'}}))
        block = message_type('TextBlock', text='Hello')
        await bridge._process_message(message_type(
            'AssistantMessage', model='claude-sonnet-current', content=[block],
            message_id='sdk-message', uuid='assistant-uuid'))
        delta = next(value for value in bridge.sent
                     if value.get('method') == 'item/agentMessage/delta')
        completed = next(value for value in bridge.sent
                         if value.get('method') == 'item/completed')
        self.assertEqual(delta['params']['itemId'], 'assistant-item')
        self.assertEqual(completed['params']['item']['id'], 'assistant-item')
        self.assertIn({'method': 'assistant/model/updated',
                       'params': {'model': 'claude-sonnet-current'}}, bridge.sent)

    async def test_rate_limit_uses_only_sdk_utilization(self):
        bridge = CaptureWorker()
        info = SimpleNamespace(utilization=.42, rate_limit_type='five_hour',
                               resets_at=1234)
        await bridge._process_message(message_type(
            'RateLimitEvent', rate_limit_info=info))
        update = bridge.sent[0]['params']['rateLimits']
        self.assertEqual(update['primary']['usedPercent'], 42)
        self.assertEqual(update['primary']['resetsAt'], 1234)

    async def test_rate_limit_reads_unified_windows(self):
        # Shape emitted by Claude Code 2.1.303: no top-level utilization.
        bridge = CaptureWorker()
        info = SimpleNamespace(utilization=None, rate_limit_type='five_hour', resets_at=1792470600,
                               raw={'status': 'allowed', 'unifiedWindows': {
                                   'five_hour': {'utilization': 0.15, 'resetsAt': 1792470600},
                                   'seven_day': {'utilization': 0.4, 'resetsAt': 1792854000},
                                   'mystery_window': {'utilization': 0.9}}})
        await bridge._process_message(message_type('RateLimitEvent', rate_limit_info=info))
        self.assertEqual(len(bridge.sent), 1)
        update = bridge.sent[0]['params']['rateLimits']
        self.assertEqual(update['limitId'], 'claude')
        self.assertEqual(update['primary'], {'usedPercent': 15.0, 'windowDurationMins': 300,
                                             'resetsAt': 1792470600})
        self.assertEqual(update['secondary']['usedPercent'], 40.0)
        self.assertEqual(update['secondary']['windowDurationMins'], 10080)

    async def test_get_usage_fills_quota_without_a_turn(self):
        report = {'subscription_type': 'max', 'rate_limits_available': True, 'rate_limits': {
            'five_hour': {'utilization': 17, 'resets_at': '2026-10-20T04:30:00.041356+00:00'},
            'seven_day': {'utilization': 15, 'resets_at': '2026-10-24T15:00:00+00:00'},
            'seven_day_opus': None,
            'model_scoped': [{'display_name': 'Fable', 'utilization': 0,
                              'resets_at': '2026-10-24T15:00:00+00:00'}]}}
        calls = []

        class Query:
            async def _send_control_request(self, request):
                calls.append(request)
                return report

        bridge = CaptureWorker()
        bridge.client = SimpleNamespace(_query=Query())
        await bridge.handle_request({'id': 5, 'method': 'account/rateLimits/read'})
        await bridge.handle_request({'id': 6, 'method': 'account/rateLimits/read'})
        self.assertEqual(calls, [{'subtype': 'get_usage'}], 'Reads are throttled')
        buckets = bridge.sent[0]['result']['rateLimitsByLimitId']
        self.assertNotIn('unavailableReason', bridge.sent[0]['result'])
        self.assertEqual(buckets['claude']['primary']['usedPercent'], 17)
        self.assertEqual(buckets['claude']['primary']['resetsAt'], 1792470600)
        self.assertEqual(buckets['claude']['secondary']['usedPercent'], 15)
        self.assertEqual(buckets['claude_fable']['limitName'], 'Fable')
        self.assertEqual(buckets['claude_fable']['primary']['usedPercent'], 0)

    async def test_get_usage_waits_for_client_swap(self):
        # On connect, thread/resume replaces the client while the usage read runs.
        order = []
        release = asyncio.Event()

        class Query:
            async def _send_control_request(self, request):
                order.append('usage started')
                await release.wait()
                order.append('usage finished')
                return {'rate_limits': {'five_hour': {'utilization': 5}}}

        class OldClient:
            _query = Query()

            async def disconnect(self):
                order.append('old client disconnected')

        bridge = CaptureWorker()
        bridge.client = OldClient()

        async def new_client(**options):
            return SimpleNamespace(_query=None)

        bridge._new_client = new_client
        refresh = asyncio.create_task(bridge._refresh_usage())
        await asyncio.sleep(0)
        swap = asyncio.create_task(bridge._replace_client(resume='thread'))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(refresh, swap)
        self.assertEqual(order, ['usage started', 'usage finished', 'old client disconnected'])
        self.assertEqual(bridge.rate_limits['claude']['primary']['usedPercent'], 5)

    async def test_get_usage_failure_reports_reason(self):
        class Query:
            async def _send_control_request(self, request):
                raise RuntimeError('Unknown control request: get_usage')

        bridge = CaptureWorker()
        bridge.client = SimpleNamespace(_query=Query())
        await bridge.handle_request({'id': 5, 'method': 'account/rateLimits/read'})
        result = bridge.sent[0]['result']
        self.assertEqual(result['rateLimitsByLimitId'], {})
        self.assertIn('could not be read', result['unavailableReason'])
        self.assertEqual(bridge.usage_checked, 0, 'A failed read must be retried next time')

    async def test_activity_follows_stream_once_per_change(self):
        bridge = CaptureWorker()
        bridge.thread_id = 'thread'
        bridge.active_turn = 'turn'
        for event in ({'type': 'message_start', 'message': {'id': 'm'}},
                      {'type': 'content_block_start', 'content_block': {'type': 'thinking'}},
                      {'type': 'content_block_start', 'content_block': {'type': 'text'}},
                      {'type': 'content_block_start', 'content_block': {
                          'type': 'tool_use', 'name': 'mcp__blender__blender_ask_user'}}):
            await bridge._process_message(message_type('StreamEvent', uuid='e', event=event))
        activity = [value['params']['activity'] for value in bridge.sent
                    if value.get('method') == 'assistant/activity']
        self.assertEqual(activity, ['Thinking', 'Writing a reply', 'Writing a question'])
        bridge.active_turn = ''
        await bridge._set_activity('Idle should not be reported')
        self.assertEqual(len([v for v in bridge.sent if v.get('method') == 'assistant/activity']), 3)

    async def test_steer_keeps_logical_turn_and_cancels_old_tool(self):
        class Client:
            def __init__(self):
                self.interrupted = asyncio.Event()

            async def interrupt(self):
                self.interrupted.set()

        bridge = CaptureWorker()
        bridge.client = Client()
        bridge.thread_id = 'thread'
        bridge.active_turn = 'same-turn'
        pending = asyncio.get_running_loop().create_future()
        bridge.tool_waiters['tool'] = (pending, 'same-turn')
        await bridge.handle_request({'id': 7, 'method': 'turn/steer', 'params': {
            'threadId': 'thread', 'expectedTurnId': 'same-turn',
            'input': [{'type': 'text', 'text': 'Use seven instead'}]}})
        result = next(value for value in bridge.sent if value.get('id') == 7)
        self.assertEqual(result['result']['turnId'], 'same-turn')
        self.assertEqual(bridge.pending_steer, ['Use seven instead'])
        self.assertTrue(pending.done())
        await asyncio.wait_for(bridge.interrupt_task, timeout=1)
        self.assertTrue(bridge.client.interrupted.is_set())

    async def test_sdk_options_disable_builtins_and_external_config(self):
        captured = {}

        class FakeSDK:
            HookMatcher = staticmethod(lambda matcher, hooks: SimpleNamespace(matcher=matcher, hooks=hooks))

            @staticmethod
            def tool(name, description, schema):
                return lambda function: SimpleNamespace(name=name, function=function)

            @staticmethod
            def create_sdk_mcp_server(name, version, tools):
                return {'name': name, 'version': version, 'tools': tools}

            @staticmethod
            def ClaudeAgentOptions(**values):
                captured.update(values)
                return values

            class ClaudeSDKClient:
                def __init__(self, options):
                    self.options = options

                async def connect(self):
                    pass

                async def get_server_info(self):
                    return {'models': [], 'account': {'subscriptionType': 'Claude Max'}}

        bridge = CaptureWorker(sdk=FakeSDK)
        await bridge._new_client(session_id='00000000-0000-0000-0000-000000000001')
        self.assertEqual(captured['tools'], ['Read'])
        [matcher] = captured['hooks']['PreToolUse']
        self.assertEqual(matcher.matcher, 'Read')
        self.assertEqual(matcher.hooks, [bridge._gate_read])
        self.assertIn('Attached files', captured['system_prompt'])
        self.assertTrue(captured['strict_mcp_config'])
        self.assertEqual(captured['setting_sources'], [])
        self.assertEqual(captured['skills'], [])
        self.assertEqual(captured['permission_mode'], 'dontAsk')
        self.assertEqual(set(captured['allowed_tools']), {
            'mcp__blender__blender_scene', 'mcp__blender__blender_python',
            'mcp__blender__blender_ask_user', 'Read'})

    async def test_read_opens_only_attached_files(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = os.path.realpath(folder)
            image = os.path.join(folder, 'ref frame.png')
            audio = os.path.join(folder, 'voice over.mp3')
            secret = os.path.join(folder, 'notes.txt')
            for path in (image, audio, secret):
                Path(path).write_bytes(b'x' * 2048)
            os.symlink(image, os.path.join(folder, 'alias.png'))
            bridge = CaptureWorker()
            prompt = bridge._prompt_with_attachments({'input': [
                {'type': 'text', 'text': 'Match this frame'},
                {'type': 'localFile', 'path': image},
                {'type': 'localFile', 'path': audio},
                {'type': 'localFile', 'path': os.path.join(folder, 'missing.pdf')},
                {'type': 'localFile', 'path': folder}]})
            self.assertTrue(prompt.startswith('Match this frame'))
            self.assertIn(f'- {image} (image/png, 2.0 KB)', prompt)
            self.assertIn(f'- {audio} (audio/mpeg, 2.0 KB)', prompt)
            self.assertNotIn('missing.pdf', prompt)
            self.assertEqual(bridge.attachments, {image, audio})

            async def decision(path):
                result = await bridge._gate_read(
                    {'tool_name': 'Read', 'tool_input': {'file_path': path}}, 'tool', {})
                return result['hookSpecificOutput']['permissionDecision']

            self.assertEqual(await decision(image), 'allow')
            self.assertEqual(await decision(os.path.join(folder, 'alias.png')), 'allow')
            self.assertEqual(await decision(os.path.join(folder, '..', os.path.basename(folder), 'voice over.mp3')), 'allow')
            self.assertEqual(await decision(secret), 'deny')
            self.assertEqual(await decision(''), 'deny')
            self.assertEqual(bridge._prompt_with_attachments({'input': [
                {'type': 'localFile', 'path': secret}]}).splitlines()[0],
                'Attached files (chosen by the user in Blender):')

    async def test_empty_quota_is_explicitly_unsupported(self):
        bridge = CaptureWorker()

        async def initialized():
            return None

        bridge.initialize = initialized
        await bridge.handle_request({'id': 4, 'method': 'account/rateLimits/read'})
        result = bridge.sent[0]['result']
        self.assertEqual(result['rateLimits'], {})
        self.assertEqual(result['unavailableReason'], worker.QUOTA_UNAVAILABLE)


if __name__ == '__main__':
    unittest.main()
