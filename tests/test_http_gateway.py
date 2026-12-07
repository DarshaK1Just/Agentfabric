import http.client
import json
import threading
import unittest
from unittest.mock import patch

from agentfabric.http_gateway import make_server
from agentfabric.operator_api import OperatorError


class GatewayTest(unittest.TestCase):
    def setUp(self):
        self.server = make_server(('127.0.0.1', 0), '/operator/selected.db', 'unit-test-secret')
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self, path, token='unit-test-secret', method='GET', headers=None):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        hdr = {'Authorization': 'Bearer ' + token} if token else {}
        hdr.update(headers or {})
        conn.request(method, path, headers=hdr)
        response = conn.getresponse()
        result = response.status, json.loads(response.read()), dict(response.getheaders())
        conn.close()
        return result

    def test_authenticated_inspect_and_replay_use_operator(self):
        with patch('agentfabric.http_gateway.OperatorClient.request', return_value={'status': 'succeeded', 'seq': 7, 'step_counts': {'succeeded': 2}, 'cancel_requested': False}) as req:
            status, result, headers = self.request('/v1/runs/demo/example/inspect')
            self.assertEqual((status, result['result']['seq']), (200, 7))
            req.assert_called_once_with('inspect', 'demo', 'example')
            self.assertNotIn('Access-Control-Allow-Origin', headers)
            self.assertEqual(headers['Cache-Control'], 'no-store')
        with patch('agentfabric.http_gateway.OperatorClient.request', return_value={'status': 'succeeded', 'seq': 7} ) as req:
            self.assertEqual(self.request('/v1/runs/demo/example/replay')[0], 200)
            req.assert_called_once_with('replay', 'demo', 'example')

    def test_auth_and_paths_fail_closed(self):
        for path, token, expected in [('/v1/runs/demo/id/inspect', '', 401), ('/v1/runs/demo/id/inspect', 'wrong', 401), ('/v1/runs/../id/inspect', 'unit-test-secret', 400), ('/v1/runs/demo/id/inspect?db=/tmp/x', 'unit-test-secret', 400)]:
            with self.subTest(path=path, token=token):
                self.assertEqual(self.request(path, token)[0], expected)
        self.assertEqual(self.request('/v1/runs/demo/id/inspect', method='POST')[0], 405)

    def test_operator_errors_are_explicit(self):
        for code, status in [('busy', 409), ('missing_run', 404), ('invalid_state', 422), ('timeout', 504), ('unavailable', 503)]:
            with self.subTest(code=code), patch('agentfabric.http_gateway.OperatorClient.request', side_effect=OperatorError(code)):
                actual, result, _ = self.request('/v1/runs/demo/id/replay')
                self.assertEqual((actual, result['error']), (status, code))

    def test_origin_is_rejected(self):
        self.assertEqual(self.request('/v1/runs/demo/id/inspect', headers={'Origin': 'https://evil.example'})[0], 403)

if __name__ == '__main__':
    unittest.main()

class NativeRuntimeGatewayTest(unittest.TestCase):
    def test_native_demo_inspection_and_replay(self):
        import tempfile
        from pathlib import Path
        from examples.durable_demo import demonstrate
        from agentfabric.storage import Store

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = demonstrate(root)
            self.assertEqual(evidence['replay_adapter_calls'], 0)
            self.assertEqual(evidence['crash']['provider_calls'], 1)
            self.assertEqual(evidence['crash']['effect_count'], 1)
            server = make_server(('127.0.0.1', 0), root / 'normal.db', 'native-test')
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            def get(operation):
                conn = http.client.HTTPConnection(*server.server_address, timeout=6)
                conn.request('GET', '/v1/runs/demo/deterministic/' + operation,
                             headers={'Authorization': 'Bearer native-test'})
                response = conn.getresponse()
                data = json.loads(response.read())
                conn.close()
                return response.status, data
            try:
                with Store(root / 'normal.db', read_only=True):
                    status, busy = get('inspect')
                    self.assertEqual((status, busy['error']), (409, 'busy'))
                status, inspected = get('inspect')
                replay_status, replayed = get('replay')
                self.assertEqual((status, replay_status), (200, 200))
                self.assertEqual(inspected, replayed)
                self.assertEqual(inspected['result']['status'], 'succeeded')
                self.assertEqual(inspected['result']['step_counts'], {'succeeded': 2})
                self.assertGreater(inspected['result']['seq'], 0)
            finally:
                server.shutdown()
                server.server_close()
                worker.join()
