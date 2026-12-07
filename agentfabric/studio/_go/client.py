"""Standard-library Unix HTTP adapter; Python retains authorization and leases."""
import hashlib
import http.client
import json
import socket
import base64


class UnixHTTP(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.host)


class Runner:
    def __init__(self, path):
        self.path = str(path)

    def call(self, method, path, body=None):
        connection = UnixHTTP(self.path, timeout=5)
        try:
            connection.request(method, path, None if body is None else json.dumps(body),
                               {"Content-Type": "application/json", "Host": "localhost"})
            response = connection.getresponse()
            raw_response=response.read(64*1024*1024+1)
            if len(raw_response)>64*1024*1024: raise ValueError('response_too_large')
            data = json.loads(raw_response)
            if response.status >= 400:
                raise ValueError(data.get("error", "runner_error"))
            if "record" in data:
                raw = data["record_json"].encode()
                if hashlib.sha256(raw).hexdigest() != data["sha256"] or json.loads(raw) != data["record"]:
                    raise ValueError("integrity_mismatch")
                for artifact in data['record'].get('artifacts',[]):
                    content=base64.b64decode(artifact['data'],validate=True)
                    if hashlib.sha256(content).hexdigest()!=artifact['sha256']:raise ValueError('artifact_integrity')
            return data
        finally:
            connection.close()

    def submit(self, request):
        return self.call("POST", "/v1/executions", request)

    def get(self, execution_id):
        if not execution_id or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in execution_id):
            raise ValueError("invalid_execution_id")
        data = self.call("GET", "/v1/executions/" + execution_id)
        if data["record"]["request"]["execution_id"] != execution_id:
            raise ValueError("identity_mismatch")
        return data

    def cancel(self, execution_id, epoch):
        self.get(execution_id)
        return self.call("POST", "/v1/executions/" + execution_id + "/cancel", {"ownership_epoch": epoch})
