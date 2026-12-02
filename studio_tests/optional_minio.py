"""OPT-IN tests against a REAL S3-compatible server (MinIO) in a disposable container.

Not collected by default discovery (the file name does not start with ``test``) because MinIO no longer publishes its image on
Docker Hub, so CI cannot pull it reproducibly. Run explicitly where the image exists locally:

    AGENTFABRIC_TEST_MINIO=1 AGENTFABRIC_TEST_DATABASE_URL=... python -m unittest studio_tests.optional_minio -v
"""
import hashlib
import os
import subprocess
import time
import unittest
import uuid
from unittest import mock

from .helpers import has_module, requires, studio_required
from .test_artifacts import SharedStoreCase, StoreContract, art, postgres_required


def _minio_available():
    import shutil
    if os.environ.get("AGENTFABRIC_TEST_MINIO") != "1" or not shutil.which("docker") or not has_module("boto3"):
        return False
    return subprocess.run(["docker", "image", "inspect", "minio/minio:latest"], capture_output=True).returncode == 0


class MinioServer:
    """A disposable MinIO container on a loopback port with throwaway credentials. Nothing outside it is touched."""

    def start(self):
        self.name = "afminio-" + uuid.uuid4().hex[:8]
        self.user, self.password = "afminio", uuid.uuid4().hex
        subprocess.run(["docker", "run", "-d", "--rm", "--name", self.name, "-p", "127.0.0.1::9000", "-e", f"MINIO_ROOT_USER={self.user}",
                        "-e", f"MINIO_ROOT_PASSWORD={self.password}", "minio/minio:latest", "server", "/data"],
                       check=True, capture_output=True)
        port = subprocess.run(["docker", "port", self.name, "9000/tcp"], capture_output=True, text=True, check=True).stdout.split(":")[-1].strip()
        self.endpoint = f"http://127.0.0.1:{port}"
        import urllib.request
        for _ in range(100):
            try:
                urllib.request.urlopen(self.endpoint + "/minio/health/live", timeout=1)
                return self
            except Exception:
                time.sleep(0.2)
        self.stop()
        raise RuntimeError("MinIO did not become ready")

    def stop(self):
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)

    def client(self):
        import boto3
        return boto3.client("s3", endpoint_url=self.endpoint, aws_access_key_id=self.user, aws_secret_access_key=self.password,
                            region_name="us-east-1")


@studio_required
@requires(_minio_available, "set AGENTFABRIC_TEST_MINIO=1 (needs Docker, the minio/minio image and boto3)")
class MinioStoreTests(StoreContract, unittest.TestCase):
    """The same store contract against a REAL S3-compatible server (MinIO), which, unlike moto, enforces PUT checksums."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.server = MinioServer().start()

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def make_store(self):
        self.bucket = "bundles-" + uuid.uuid4().hex[:10]
        self.server.client().create_bucket(Bucket=self.bucket)
        env = mock.patch.dict(os.environ, {"AWS_ACCESS_KEY_ID": self.server.user, "AWS_SECRET_ACCESS_KEY": self.server.password,
                                           "AWS_DEFAULT_REGION": "us-east-1"})
        env.start()
        self.addCleanup(env.stop)
        return art.S3Store(self.bucket, "af", endpoint_url=self.server.endpoint)

    def corrupt(self, ws, sha):
        self.store.client.put_object(Bucket=self.bucket, Key=self.store._key(ws, sha), Body=b"tampered bytes")

    def test_the_service_itself_rejects_bytes_that_do_not_match_the_declared_checksum(self):
        import base64
        from botocore.exceptions import ClientError
        wrong = base64.b64encode(hashlib.sha256(b"something else").digest()).decode()
        with self.assertRaises(ClientError) as caught:
            self.store.client.put_object(Bucket=self.bucket, Key="af/probe", Body=b"payload", ChecksumSHA256=wrong)
        self.assertIn(caught.exception.response["Error"]["Code"], ("BadDigest", "InvalidRequest", "XAmzContentSHA256Mismatch", "XAmzContentChecksumMismatch"))


@postgres_required
@requires(_minio_available, "set AGENTFABRIC_TEST_MINIO=1 (needs Docker, the minio/minio image and boto3)")
class MinioTwoEnvironmentTests(SharedStoreCase):
    """Two isolated environments (own data directories, no shared files) sharing only PostgreSQL and a REAL S3-compatible bucket."""

    def setUp(self):
        self.minio = MinioServer().start()
        self.addCleanup(self.minio.stop)
        self.bucket = "af-" + uuid.uuid4().hex[:10]
        self.minio.client().create_bucket(Bucket=self.bucket)
        env = mock.patch.dict(os.environ, {"AWS_ACCESS_KEY_ID": self.minio.user, "AWS_SECRET_ACCESS_KEY": self.minio.password,
                                           "AWS_DEFAULT_REGION": "us-east-1", "AGENTFABRIC_S3_ENDPOINT_URL": self.minio.endpoint})
        env.start()
        self.addCleanup(env.stop)
        super().setUp()

    def make_artifact_store(self):
        return f"s3://{self.bucket}/agentfabric"

    def test_a_run_executed_in_one_environment_is_served_and_verified_by_another_through_a_real_bucket(self):
        self.start_worker()
        run = self.run_on_a()
        objects = [o["Key"] for o in self.minio.client().list_objects_v2(Bucket=self.bucket).get("Contents", [])]
        self.assertEqual(len(objects), 1)
        self.assertTrue(objects[0].startswith(f"agentfabric/{self.workspace}/sha256/"))
        settings_b, client_b = self.environment_b()
        self.assertFalse((settings_b.runs_dir / self.workspace / run["id"]).exists())
        response = self.get_on(client_b, f"/v1/runs/{run['id']}")
        self.assertEqual(response.status_code, 200, response.text)
        detail = response.json()
        self.assertEqual(detail["evidence"]["integrity"], {"ok": True, "problems": []})
        self.assertEqual(detail["ledger"], run["ledger"])
        # corrupt the object in the real bucket: environment B refuses it
        key = objects[0]
        self.minio.client().put_object(Bucket=self.bucket, Key=key, Body=b"tampered")
        import shutil
        shutil.rmtree(settings_b.runs_dir / self.workspace / run["id"])
        response = self.get_on(client_b, f"/v1/runs/{run['id']}/events")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (422, "artifact_corrupt"))


if __name__ == "__main__":
    unittest.main()
