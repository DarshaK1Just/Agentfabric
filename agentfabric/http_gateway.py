"""Loopback-only, read-only HTTP bridge to the S07 local operator protocol.

Put a trusted same-origin reverse proxy in front of this service for browser use.
This is a local development bridge, not a multi-user authentication system.
"""
import argparse
import hmac
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit

from .codec import identifier
from .errors import ValidationError
from .operator_api import OperatorClient, OperatorError

ERROR_STATUS = {'bad_request': 400, 'busy': 409, 'missing_database': 503,
                'missing_run': 404, 'invalid_state': 422, 'unavailable': 503,
                'timeout': 504}


def make_server(address, database, token):
    if address[0] != '127.0.0.1' or not token or len(token) > 512 or not token.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in token):
        raise ValueError('loopback address and nonempty ASCII token required')
    client = OperatorClient(database)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def log_message(self, format, *args):
            pass  # Do not log credentials, identifiers, or request paths.

        def respond(self, status, payload):
            data = json.dumps(payload, separators=(',', ':')).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(data)
            self.close_connection = True

        def do_GET(self):
            if self.headers.get('Origin') or self.headers.get('Sec-Fetch-Site') == 'cross-site':
                return self.respond(403, {'v': 1, 'error': 'forbidden'})
            auth = self.headers.get('Authorization', '')
            if not hmac.compare_digest(auth.encode('utf-8'), ('Bearer ' + token).encode('ascii')):
                return self.respond(401, {'v': 1, 'error': 'unauthorized'})
            host = self.headers.get('Host', '')
            port = self.server.server_port
            if host not in (f'127.0.0.1:{port}', f'localhost:{port}'):
                return self.respond(400, {'v': 1, 'error': 'bad_request'})
            parsed = urlsplit(self.path)
            parts = parsed.path.split('/')
            if len(self.path) > 512 or parsed.query or parsed.fragment or len(parts) != 6 or parts[:3] != ['', 'v1', 'runs'] or parts[5] not in ('inspect', 'replay'):
                return self.respond(400, {'v': 1, 'error': 'bad_request'})
            try:
                if parts[3] in ('.', '..') or parts[4] in ('.', '..'):
                    raise ValidationError('Invalid identifier')
                namespace, run_id = identifier(parts[3]), identifier(parts[4])
                result = client.request(parts[5], namespace, run_id)
                return self.respond(200, {'v': 1, 'result': result})
            except ValidationError:
                return self.respond(400, {'v': 1, 'error': 'bad_request'})
            except OperatorError as exc:
                code = str(exc) if str(exc) in ERROR_STATUS else 'unavailable'
                return self.respond(ERROR_STATUS[code], {'v': 1, 'error': code})
            except Exception:
                return self.respond(503, {'v': 1, 'error': 'unavailable'})

        def unsupported(self):
            self.respond(405, {'v': 1, 'error': 'method_not_allowed'})
        do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = unsupported

    return HTTPServer(address, Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True, help='operator-selected database path')
    parser.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    token = os.environ.get('AGENTFABRIC_GATEWAY_TOKEN', '')
    server = make_server(('127.0.0.1', args.port), args.db, token)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
