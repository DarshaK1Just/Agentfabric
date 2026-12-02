"""Author integration tests: actual API process, Unix runner and real Docker."""

import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import uuid
import httpx
from studio_tests.test_runner_protocol import RunnerCase, SECRET
from studio_tests.test_dispatch import actions
from agentfabric.studio.auth import Principal


class GoBridgeTests(RunnerCase):
    def test_real_execution_registers_artifact_and_exact_retry_does_not_dispatch(self):
        self.assertIsNotNone(
            importlib.util.find_spec("agentfabric.studio.go_bridge"),
            "protocol bridge is missing",
        )
        from agentfabric.studio.go_bridge import (
            GoBridge,
            BridgeUncertain,
            PublicationIncomplete,
            AuthorityRejected,
        )

        image = os.environ.get("AF_SANDBOX_IMAGE")
        binary = os.environ.get("AF_GO_BINARY")
        if not image or not binary:
            self.skipTest("AF_SANDBOX_IMAGE and AF_GO_BINARY required")
        with tempfile.TemporaryDirectory(prefix="af-bridge-") as tmp:
            sock = str(Path(tmp) / "runner.sock")
            # Never give the supervisor the Python master execution secret.
            env = {
                k: v
                for k, v in os.environ.items()
                if k in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT")
            }
            runner = subprocess.Popen(
                [
                    binary,
                    "-initialize",
                    "-state",
                    tmp,
                    "-socket",
                    sock,
                    "-workspace",
                    self.workspace,
                    "-enable-docker",
                ],
                env=env,
                stderr=subprocess.DEVNULL,
            )
            self.addCleanup(
                lambda: (
                    runner.poll() is None
                    and (runner.terminate(), runner.wait(timeout=27))
                )
            )
            from agentfabric.studio._go.client import Runner

            local = Runner(sock)
            for _ in range(100):
                try:
                    health = local.call("GET", "/v1/health")
                    break
                except OSError:
                    time.sleep(0.02)
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            server = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "agentfabric.studio",
                    "serve",
                    "--port",
                    str(port),
                    "--data-dir",
                    str(self.data_dir),
                ],
                env={**self.server_env(), "AGENTFABRIC_EXECUTION_SECRET": SECRET},
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.addCleanup(
                lambda: (
                    server.poll() is None
                    and (server.terminate(), server.wait(timeout=10))
                )
            )
            url = f"http://127.0.0.1:{port}"
            for _ in range(100):
                try:
                    if httpx.get(url + "/v1/health").status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.03)
            bridge = GoBridge(
                url,
                self.op_key,
                self.token(),
                self.workspace,
                self.claim_body(),
                sock,
                health["instance_id"],
                image,
            )
            code = 'def run(ctx):\n    return {"answer": 42}\n'
            args = bridge.workload_identity(code, {})
            policy, _ = actions.register_policy(
                self.conn,
                self.workspace,
                "go-execution",
                {
                    "policy_version": 1,
                    "rules": [
                        {
                            "id": "harness",
                            "tool": "execute_harness",
                            "environments": ["staging"],
                            "decision": "allow",
                        }
                    ],
                },
            )
            auth, _ = actions.create_request(
                self.conn,
                Principal(self.workspace, "bridge-test", "operator"),
                policy,
                "execute_harness",
                "staging",
                args,
                self.claim1["id"],
                uuid.uuid4().hex,
                "go_runner",
            )
            operation = dict(
                op_id="go-bridge-test",
                tool="execute_harness",
                provider="go_runner",
                environment="staging",
                args=args,
                authorization_id=auth["id"],
            )
            result = bridge.execute(code, {}, operation, deadline_seconds=60)
            self.assertEqual(
                result["sandbox"].payload["outcome"]["result"], {"answer": 42}
            )
            self.assertTrue(result["artifact"]["integrity_verified"])
            self.assertFalse(result["artifact"]["business_outcome_verified"])
            download = self.get(
                "/v1/artifacts/" + result["artifact"]["id"] + "/content"
            )
            self.assertEqual(download.status_code, 200, download.text[:200])
            import hashlib

            self.assertEqual(
                hashlib.sha256(download.content).hexdigest(),
                result["artifact"]["sha256"],
            )
            again = bridge.execute(code, {}, operation, deadline_seconds=60)
            self.assertEqual(again["artifact"]["id"], result["artifact"]["id"])
            self.assertEqual(again["execution_id"], result["execution_id"])
            # Actual supervisor restart retains the pinned incarnation and completed receipt.
            runner.kill()
            runner.wait(timeout=5)
            runner = subprocess.Popen(
                [
                    binary,
                    "-state",
                    tmp,
                    "-socket",
                    sock,
                    "-workspace",
                    self.workspace,
                    "-enable-docker",
                ],
                env=env,
                stderr=subprocess.DEVNULL,
            )
            for _ in range(100):
                try:
                    if (
                        local.call("GET", "/v1/health")["instance_id"]
                        == health["instance_id"]
                    ):
                        break
                except OSError:
                    pass
                time.sleep(0.02)
            recovered = bridge.execute(code, {}, operation, deadline_seconds=60)
            self.assertEqual(recovered["artifact"]["id"], result["artifact"]["id"])
            self.assertEqual(
                self.conn.execute(
                    "SELECT attempts FROM effect_intents WHERE op_id=?",
                    ("go-bridge-test",),
                ).fetchone()[0],
                1,
            )
            self.assertEqual(len(self.get("/v1/artifacts").json()["items"]), 1)

            # Operational backup must preserve registered Go objects, not just native runs.
            from agentfabric.studio.backup import create_backup

            with tempfile.TemporaryDirectory() as backup_dir:
                backup = create_backup(
                    self.conn, self.settings, Path(backup_dir) / "snapshot"
                )
                self.assertEqual(
                    backup["artifacts"], 1, "registered Go artifact omitted from backup"
                )
                from agentfabric.studio.backup import (
                    encrypt_backup,
                    decrypt_backup,
                    restore_backup,
                    verify_backup,
                )
                from agentfabric.studio.config import Settings
                from agentfabric.studio.artifacts import open_store
                import base64

                keys = "test:" + base64.b64encode(os.urandom(32)).decode()
                encrypted = Path(backup_dir) / "snapshot.encrypted"
                encrypt_backup(Path(backup_dir) / "snapshot", encrypted, keys)
                plain = decrypt_backup(encrypted, Path(backup_dir) / "decrypted", keys)
                self.assertEqual(verify_backup(plain), [])
                target = Settings(data_dir=Path(backup_dir) / "restored")
                restore_backup(plain, target)
                fetched = Path(backup_dir) / "restored-evidence.tar"
                open_store(target).get_to(
                    self.workspace, result["artifact"]["sha256"], fetched
                )
                self.assertEqual(
                    hashlib.sha256(fetched.read_bytes()).hexdigest(),
                    result["artifact"]["sha256"],
                )
                manifest_file = Path(backup_dir) / "snapshot/manifest.json"
                old_manifest = json.loads(manifest_file.read_text())
                old_manifest["artifacts"] = []
                manifest_file.write_text(json.dumps(old_manifest))
                self.assertTrue(
                    verify_backup(Path(backup_dir) / "snapshot"),
                    "legacy snapshot omitting registered evidence must not verify",
                )
            # Lost registration response: real server commits, caller loses acknowledgement.
            original = bridge.call
            lost = [False]

            def lose_registration(method, path, *a, **kw):
                value = original(method, path, *a, **kw)
                if path.endswith("/register") and not lost[0]:
                    lost[0] = True
                    raise BridgeUncertain("injected lost registration response")
                return value

            bridge.call = lose_registration
            with self.assertRaises(PublicationIncomplete):
                bridge.execute(code, {}, operation, deadline_seconds=60)
            bridge.call = original
            resumed = bridge.execute(code, {}, operation, deadline_seconds=60)
            self.assertEqual(resumed["artifact"]["id"], result["artifact"]["id"])
            self.assertEqual(
                self.conn.execute(
                    "SELECT attempts FROM effect_intents WHERE op_id=?",
                    ("go-bridge-test",),
                ).fetchone()[0],
                1,
            )
            # Expected incarnation is external authority, never learned anew on restart.
            bad = GoBridge(
                url,
                self.op_key,
                self.token(),
                self.workspace,
                self.claim_body(),
                sock,
                "a" * 64,
                image,
            )
            with self.assertRaises(BridgeUncertain):
                bad.execute(code, {}, operation)
            with self.assertRaises(ValueError):
                bridge.execute(code + "# changed", {}, operation)
            # A valid token for job1 cannot admit another claimed job.
            job2, claim2 = self.new_job("w2")
            foreign = GoBridge(
                url,
                self.op_key,
                self.token(),
                self.workspace,
                {
                    "job_id": claim2["id"],
                    "worker_id": "w2",
                    "lease_epoch": claim2["lease_epoch"],
                },
                sock,
                health["instance_id"],
                image,
            )
            with self.assertRaises(AuthorityRejected):
                foreign.execute(code, {}, operation)
            # Execution succeeds, but authority expires before publication: explicit incomplete result.
            auth2, _ = actions.create_request(
                self.conn,
                Principal(self.workspace, "bridge-test", "operator"),
                policy,
                "execute_harness",
                "staging",
                args,
                claim2["id"],
                uuid.uuid4().hex,
                "go_runner",
            )
            near = GoBridge(
                url,
                self.op_key,
                self.token(claim2),
                self.workspace,
                {
                    "job_id": claim2["id"],
                    "worker_id": "w2",
                    "lease_epoch": claim2["lease_epoch"],
                },
                sock,
                health["instance_id"],
                image,
            )
            publish = near.publish

            def expire_before_publication(execution_id, record):
                self.conn.execute(
                    "UPDATE jobs SET deadline_ts=0 WHERE id=?", (claim2["id"],)
                )
                return publish(execution_id, record)

            near.publish = expire_before_publication
            from unittest.mock import patch
            from agentfabric.studio._go.client import Runner as Transport

            submit = Transport.submit
            submissions = []

            def lost_submit_response(client, request):
                value = submit(client, request)
                submissions.append(request["execution_id"])
                if len(submissions) == 1:
                    raise OSError("lost response after real Go acceptance")
                return value

            with patch.object(Transport, "submit", new=lost_submit_response):
                with self.assertRaises(PublicationIncomplete):
                    near.execute(
                        code,
                        {},
                        {
                            **operation,
                            "op_id": "go-deadline-publication",
                            "authorization_id": auth2["id"],
                        },
                        deadline_seconds=60,
                    )
            self.assertEqual(
                len(submissions),
                1,
                "lost Go response must GET the same execution, not POST again",
            )
            self.assertEqual(
                self.conn.execute(
                    "SELECT COUNT(*) FROM registered_artifacts WHERE job_id=?",
                    (claim2["id"],),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                self.conn.execute(
                    "SELECT status FROM effect_intents WHERE op_id=?",
                    ("go-deadline-publication",),
                ).fetchone()[0],
                "succeeded",
            )
            # Real Go completion lost before Python completion, and after completion before registration.
            # Changed ownership never authorizes reuse of the old attempt for another dispatch/publication.
            from agentfabric.studio import jobs

            for recovery in (
                "same-claim",
                "new-claim-before-complete",
                "new-claim-before-publish",
            ):
                with self.subTest(recovery=recovery):
                    _, claim = self.new_job("recover-" + recovery)
                    recovering = GoBridge(
                        url,
                        self.op_key,
                        self.token(claim),
                        self.workspace,
                        {
                            "job_id": claim["id"],
                            "worker_id": claim["lease_owner"],
                            "lease_epoch": claim["lease_epoch"],
                        },
                        sock,
                        health["instance_id"],
                        image,
                    )
                    allow, _ = actions.create_request(
                        self.conn,
                        Principal(self.workspace, "bridge-test", "operator"),
                        policy,
                        "execute_harness",
                        "staging",
                        args,
                        claim["id"],
                        uuid.uuid4().hex,
                        "go_runner",
                    )
                    op = {
                        **operation,
                        "op_id": "recover-" + recovery,
                        "authorization_id": allow["id"],
                    }
                    completion = []
                    call = recovering.call

                    def interrupted(method, path, body=None, **kwargs):
                        if path.endswith("/complete"):
                            completion.append((path, body))
                            if recovery == "new-claim-before-publish":
                                call(method, path, body, **kwargs)
                            raise BridgeUncertain(
                                "injected process loss after real Go completion"
                            )
                        return call(method, path, body, **kwargs)

                    recovering.call = interrupted
                    with self.assertRaises(BridgeUncertain):
                        recovering.execute(code, {}, op, deadline_seconds=60)
                    recovering.call = call
                    self.assertEqual(len(completion), 1)
                    path, body = completion[0]
                    execution_id = body["receipt"]["execution_id"]
                    self.assertEqual(
                        local.get(execution_id)["record"]["status"], "succeeded"
                    )
                    if recovery == "same-claim":
                        with self.assertRaises(AuthorityRejected):
                            recovering.execute(code, {}, op, deadline_seconds=60)
                        # Only the original authenticated attempt can report its existing execution fact.
                        call("POST", path, body)
                        with patch.object(
                            Transport,
                            "submit",
                            side_effect=AssertionError("recovery redispatched"),
                        ):
                            recovered = recovering.execute(
                                code, {}, op, deadline_seconds=60
                            )
                        self.assertEqual(recovered["execution_id"], execution_id)
                    else:
                        self.conn.execute(
                            "UPDATE jobs SET lease_expires_ts=0 WHERE id=?",
                            (claim["id"],),
                        )
                        taken = jobs.claim(self.conn, "replacement", 30)
                        self.assertEqual(taken["id"], claim["id"])
                        replacement = GoBridge(
                            url,
                            self.op_key,
                            self.token(taken),
                            self.workspace,
                            {
                                "job_id": taken["id"],
                                "worker_id": taken["lease_owner"],
                                "lease_epoch": taken["lease_epoch"],
                            },
                            sock,
                            health["instance_id"],
                            image,
                        )
                        with patch.object(
                            Transport,
                            "submit",
                            side_effect=AssertionError("new lease redispatched"),
                        ):
                            with self.assertRaises(
                                (AuthorityRejected, BridgeUncertain)
                            ):
                                replacement.execute(code, {}, op, deadline_seconds=60)
                            if recovery == "new-claim-before-complete":
                                self.assertTrue(
                                    call("POST", path, body)["stale_completion"]
                                )
                            with self.assertRaises(BridgeUncertain):
                                replacement.execute(code, {}, op, deadline_seconds=60)
                        self.assertEqual(
                            self.conn.execute(
                                "SELECT COUNT(*) FROM registered_artifacts WHERE job_id=?",
                                (claim["id"],),
                            ).fetchone()[0],
                            0,
                        )
                    self.assertEqual(
                        self.conn.execute(
                            "SELECT attempts FROM effect_intents WHERE op_id=?",
                            (op["op_id"],),
                        ).fetchone()[0],
                        1,
                    )
                    self.conn.execute(
                        "UPDATE jobs SET status='failed',lease_owner=NULL WHERE id=?",
                        (claim["id"],),
                    )
            # Lose authoritative permission only AFTER real Docker reports the workload running.
            # Cancellation, lease expiry and deadline expiry all cancel the SAME Go identity.
            from agentfabric.studio import jobs
            from agentfabric.studio._go.sandbox import Limits

            slow_code = "import time\ndef run(ctx):\n    time.sleep(15)\n    return {'done': True}\n"
            for loss in ("cancel", "lease", "deadline"):
                with self.subTest(authority_loss=loss):
                    _, claim = self.new_job("loss-" + loss)
                    losing = GoBridge(
                        url,
                        self.op_key,
                        self.token(claim),
                        self.workspace,
                        {
                            "job_id": claim["id"],
                            "worker_id": claim["lease_owner"],
                            "lease_epoch": claim["lease_epoch"],
                        },
                        sock,
                        health["instance_id"],
                        image,
                    )
                    slow_args = losing.workload_identity(slow_code, {})
                    allowed, _ = actions.create_request(
                        self.conn,
                        Principal(self.workspace, "bridge-test", "operator"),
                        policy,
                        "execute_harness",
                        "staging",
                        slow_args,
                        claim["id"],
                        uuid.uuid4().hex,
                        "go_runner",
                    )
                    submitted = []

                    def revoke_after_real_start(client, request):
                        response = submit(client, request)
                        submitted.append(request["execution_id"])
                        name = response["record"]["container_name"]
                        running = False
                        until = time.monotonic() + 5
                        while time.monotonic() < until:
                            probe = subprocess.run(
                                [
                                    "docker",
                                    "inspect",
                                    "--format",
                                    "{{.State.Running}}",
                                    name,
                                ],
                                capture_output=True,
                                text=True,
                                timeout=2,
                            )
                            if probe.returncode == 0 and probe.stdout.strip() == "true":
                                running = True
                                break
                            time.sleep(0.02)
                        self.assertTrue(
                            running,
                            "test must revoke authority during actual execution",
                        )
                        if loss == "cancel":
                            jobs.cancel(self.conn, self.workspace, claim["id"])
                        elif loss == "lease":
                            self.conn.execute(
                                "UPDATE jobs SET lease_expires_ts=0 WHERE id=?",
                                (claim["id"],),
                            )
                        else:
                            self.conn.execute(
                                "UPDATE jobs SET deadline_ts=0 WHERE id=?",
                                (claim["id"],),
                            )
                        return response

                    with patch.object(Transport, "submit", new=revoke_after_real_start):
                        with self.assertRaises(BridgeUncertain):
                            losing.execute(
                                slow_code,
                                {},
                                {
                                    **operation,
                                    "op_id": "loss-" + loss,
                                    "args": slow_args,
                                    "authorization_id": allowed["id"],
                                },
                                deadline_seconds=60,
                                limits=Limits(timeout_s=20),
                            )
                    self.assertEqual(len(submitted), 1)
                    until = time.monotonic() + 10
                    while time.monotonic() < until:
                        stopped = local.get(submitted[0])["record"]
                        if stopped["status"] not in ("accepted", "running"):
                            break
                        time.sleep(0.02)
                    self.assertIn(stopped["status"], ("cancelled", "uncertain"))
                    self.assertEqual(
                        self.conn.execute(
                            "SELECT COUNT(*) FROM registered_artifacts WHERE job_id=?",
                            (claim["id"],),
                        ).fetchone()[0],
                        0,
                    )
                    # Resolve only the test queue row, never the external intent/effect, to avoid reclaiming it in another subcase.
                    self.conn.execute(
                        "UPDATE jobs SET status='failed', lease_owner=NULL WHERE id=?",
                        (claim["id"],),
                    )
            # Download is workspace-scoped and rechecks actual stored bytes.
            _, other_key, _ = self.make_workspace("other-download")
            self.assertEqual(
                self.get(
                    "/v1/artifacts/" + result["artifact"]["id"] + "/content",
                    key=other_key,
                ).status_code,
                404,
            )
            other = GoBridge(
                url,
                other_key,
                self.token(),
                self.workspace,
                self.claim_body(),
                sock,
                health["instance_id"],
                image,
            )
            with self.assertRaises(AuthorityRejected):
                other.execute(code, {}, operation)
            from agentfabric.studio.artifacts import LocalStore

            if isinstance(self.conn.files.store, LocalStore):
                stored = self.conn.files.store._path(
                    self.workspace, result["artifact"]["sha256"]
                )
                original_bytes = stored.read_bytes()
                stored.write_bytes(b"corrupt")
                self.assertEqual(
                    self.get(
                        "/v1/artifacts/" + result["artifact"]["id"] + "/content"
                    ).status_code,
                    422,
                )
                stored.write_bytes(original_bytes)
            # No deadline extension to salvage late evidence publication.
            self.conn.execute(
                "UPDATE jobs SET deadline_ts=0 WHERE id=?", (self.claim1["id"],)
            )
            record = local.get(result["execution_id"])["record"]
            with self.assertRaises(PublicationIncomplete):
                bridge.publish(result["execution_id"], record)
            self.assertEqual(
                self.conn.execute(
                    "SELECT deadline_ts FROM jobs WHERE id=?", (self.claim1["id"],)
                ).fetchone()[0],
                0,
            )
