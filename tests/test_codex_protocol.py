import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('codex_protocol', Path(__file__).resolve().parents[1]/'blender_assistant/protocol.py')
protocol = importlib.util.module_from_spec(spec)
spec.loader.exec_module(protocol)


class ProtocolTests(unittest.TestCase):
    def test_real_percentages_and_unavailable_balance(self):
        payload = dict(rateLimits=dict(primary=dict(usedPercent=17, windowDurationMins=10080, resetsAt=123)))
        self.assertEqual(protocol.quota_windows(payload)[0]['remaining'], 83)
        self.assertEqual(protocol.quota_windows({}), [])

    def test_multi_bucket_and_zero_are_preserved(self):
        rows = protocol.quota_windows(dict(rateLimitsByLimitId={
            'codex':dict(primary=dict(usedPercent=100)),
            'other':dict(primary=dict(usedPercent=0), secondary=dict(usedPercent=50))}))
        self.assertEqual([r['remaining'] for r in rows], [0, 100, 50])

    def test_server_request_is_not_mistaken_for_response(self):
        client = protocol.Client('/fake/codex', '/tmp')
        received = []
        client.pending[7] = (lambda result, error: received.append(result), 10**20, 'test')
        server_request = dict(id=7, method='item/tool/call', params={'tool':'blender_scene'})
        client.events.put(server_request)
        client.events.put(dict(id=7, result={'ok':True}))
        events = []
        client.drain(events.append)
        self.assertEqual(events, [server_request])
        self.assertEqual(received, [{'ok':True}])

    def test_disconnect_fails_pending_requests(self):
        client = protocol.Client('/fake/codex', '/tmp')
        received = []
        client.pending[1] = (lambda result,error: received.append(error), 10**20, 'account/read')
        client.events.put({'local':'disconnected'})
        client.drain(lambda event: None)
        self.assertIn('account/read', received[0]['message'])
        self.assertEqual(client.pending, {})

    def test_transport_is_stdio_and_does_not_inherit_mcp(self):
        command = protocol.server_command('/fake/codex')
        self.assertIn('stdio://', command)
        self.assertIn('mcp_servers={}', command)
        self.assertNotIn('--dangerously-bypass-approvals-and-sandbox', command)


if __name__ == '__main__':
    unittest.main()
