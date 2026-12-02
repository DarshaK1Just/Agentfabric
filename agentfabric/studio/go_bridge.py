"""Scoped-token external execution bridge. Python remains the only authority.

The trusted claim holder supplies the token and an externally pinned incarnation.
This module never derives tokens, claims jobs, extends leases or chooses fallback.
"""

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import urllib.error
import urllib.parse
import urllib.request

from . import artifacts


class BridgeUncertain(RuntimeError):
    """An execution/authority response is ambiguous; reconcile, never redispatch."""


class PublicationIncomplete(RuntimeError):
    """Execution facts exist but authoritative artifact publication is incomplete."""


class AuthorityRejected(RuntimeError):
    def __init__(self, code, status):
        super().__init__(code)
        self.code, self.status = code, status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None  # Authority credentials never follow redirects, even within one origin.


class GoBridge:
    def __init__(
        self,
        url,
        operator_key,
        execution_token,
        workspace,
        claim,
        socket,
        expected_incarnation,
        image,
    ):
        from ._go.client import Runner

        if (
            set(claim) != {"job_id", "worker_id", "lease_epoch"}
            or not expected_incarnation
        ):
            raise ValueError("explicit_claim_and_incarnation_required")
        self.url, self.key, self.token = url.rstrip("/"), operator_key, execution_token
        self.workspace, self.claim = workspace, dict(claim)
        self.runner, self.incarnation, self.image = (
            Runner(socket),
            expected_incarnation,
            image,
        )
        self.socket = socket
        self.admission = None

    def call(self, method, path, body=None, data=None, idempotency_key=None):
        raw = (
            data
            if data is not None
            else (None if body is None else json.dumps(body).encode())
        )
        req = urllib.request.Request(
            self.url + path,
            data=raw,
            method=method,
            headers={
                "Authorization": "Bearer " + self.key,
                "X-Execution-Token": self.token,
                "Content-Type": "application/octet-stream"
                if data is not None
                else "application/json",
            },
        )
        if idempotency_key:
            req.add_header("Idempotency-Key", idempotency_key)
        try:
            with urllib.request.build_opener(_NoRedirect()).open(req, timeout=5) as response:
                payload = response.read(2 * 1024 * 1024 + 1)
                if len(payload) > 2 * 1024 * 1024:
                    raise BridgeUncertain("authority_response_limit")
                return json.loads(payload)
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                raise BridgeUncertain("authority_redirect_refused") from None
            error = json.loads(exc.read(262144)).get("error", {})
            raise AuthorityRejected(
                error.get("code", "authority_rejected"), exc.code
            ) from None
        except (OSError, ValueError) as exc:
            raise BridgeUncertain("authority_response_unknown") from exc

    @property
    def bound(self):
        return {**self.claim, "incarnation": self.incarnation}

    def workload_identity(self, code, fixtures):
        return {
            "harness_sha256": hashlib.sha256(code.encode()).hexdigest(),
            "fixtures_sha256": hashlib.sha256(
                json.dumps(fixtures, sort_keys=True).encode()
            ).hexdigest(),
            "image": self.image,
        }

    def check(self):
        health = self.runner.call("GET", "/v1/health")
        if health["instance_id"] != self.incarnation:
            raise BridgeUncertain("runner_incarnation_changed")
        query = urllib.parse.urlencode(
            {
                "worker_id": self.claim["worker_id"],
                "lease_epoch": self.claim["lease_epoch"],
            }
        )
        state = self.call("GET", f"/v1/executions/{self.claim['job_id']}/state?{query}")
        admission = state.get("admission")
        if (
            state.get("job_id") != self.claim["job_id"]
            or not state["proceed"]
            or not admission
            or admission["incarnation"] != self.incarnation
            or state["lease_epoch"] != self.claim["lease_epoch"]
            or (
                self.admission and state["deadline_ts"] != self.admission["deadline_ts"]
            )
        ):
            raise AuthorityRejected("execution_authority_lost", 409)
        return state

    def publish(self, execution_id, record):
        # Reconstructible solely from the durable Go receipt. No second registry.
        with tempfile.TemporaryDirectory(prefix="af-go-evidence-") as tmp:
            root = Path(tmp)
            tree = root / "files"
            tree.mkdir()
            scratch = root / "bundle"
            scratch.mkdir()
            (tree / "runner-receipt.json").write_text(
                json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
            )
            bundle, sha, size, manifest = artifacts.pack(tree, scratch)
            try:
                intent = self.call(
                    "POST",
                    "/v1/artifacts/intents",
                    {
                        **self.bound,
                        "kind": "runner_output",
                        "sha256": sha,
                        "size": size,
                        "manifest": {"files": manifest["files"]},
                    },
                )
                if intent["status"] == "pending":
                    query = urllib.parse.urlencode(self.bound)
                    self.call(
                        "PUT",
                        f"/v1/artifacts/intents/{intent['id']}/content?{query}",
                        data=Path(bundle).read_bytes(),
                    )
                registered = self.call(
                    "POST", f"/v1/artifacts/intents/{intent['id']}/register", self.bound
                )
                if (
                    registered["sha256"] != sha
                    or registered["size"] != size
                    or registered["manifest"] != {"files": manifest["files"]}
                    or registered["job_id"] != self.claim["job_id"]
                    or registered["lease_epoch"] != self.claim["lease_epoch"]
                    or registered["incarnation"] != self.incarnation
                    or registered["job_attempt"] != self.admission["job_attempt"]
                ):
                    raise BridgeUncertain("artifact_identity_mismatch")
                return registered
            except (AuthorityRejected, BridgeUncertain, OSError) as exc:
                raise PublicationIncomplete(
                    f"{execution_id}: artifact publication incomplete; original deadline retained"
                ) from exc

    @staticmethod
    def result(record):
        from ._go.sandbox import SandboxResult

        payload = None
        for line in reversed(record.get("stdout", record["output"]).splitlines()):
            if line.startswith("AF_RESULT:"):
                try:
                    payload = json.loads(line[len("AF_RESULT:") :])
                except ValueError:
                    pass
                break
        host = (record.get("host_inspect") or [{}])[0]
        request = record["request"]
        elapsed = max(
            0,
            int(
                (
                    datetime.fromisoformat(record["finished_at"].replace("Z", "+00:00"))
                    - datetime.fromisoformat(
                        record["started_at"].replace("Z", "+00:00")
                    )
                ).total_seconds()
                * 1000
            ),
        )
        return SandboxResult(
            record["exit_code"],
            False,
            bool(host.get("State", {}).get("OOMKilled")),
            record["output_truncated"],
            record.get("stdout", record["output"])[-2000:],
            record.get("stderr", "")[-2000:],
            payload,
            elapsed,
            {
                "backend": "go-docker",
                "image": request["image"],
                "network": host.get("HostConfig", {}).get("NetworkMode"),
                "memory_mb": request["memory_bytes"] // 1048576,
                "pids": request["pids"],
                "cpus": request["cpus"],
                "timeout_s": request.get("timeout_seconds"),
            },
            {
                "attested": record["attested"],
                "request_digest": record["request_digest"],
            },
        )

    def execute(self, code, fixtures, operation, *, deadline_seconds=600, limits=None):
        from ._go.sandbox import GoSandbox, Limits

        if (
            operation["tool"] != "execute_harness"
            or operation["provider"] != "go_runner"
        ):
            raise ValueError("execution_provider_scope_mismatch")
        if operation["args"] != self.workload_identity(code, fixtures):
            raise ValueError("authorized_workload_mismatch")
        if self.runner.call("GET", "/v1/health")["instance_id"] != self.incarnation:
            raise BridgeUncertain("runner_incarnation_changed")
        self.admission = self.call(
            "POST",
            "/v1/executions/admit",
            {**self.bound, "deadline_seconds": deadline_seconds},
        )
        if any(self.admission.get(k) != v for k, v in self.bound.items()):
            raise BridgeUncertain("admission_identity_mismatch")
        self.check()
        deadline_ts = self.admission["deadline_ts"]
        if deadline_ts is None:
            raise AuthorityRejected("unbounded_execution_unsupported", 422)
        deadline = datetime.fromtimestamp(deadline_ts, timezone.utc).isoformat()
        if deadline_ts - datetime.now(timezone.utc).timestamp() > 3600:
            raise AuthorityRejected("runner_deadline_limit", 422)
        began = self.call("POST", "/v1/dispatch/begin", {**operation, **self.bound})
        intent = began["intent"]
        if (
            intent["job_id"] != self.claim["job_id"]
            or intent["lease_epoch"] != self.claim["lease_epoch"]
        ):
            raise BridgeUncertain("prior_claim_requires_reconciliation")
        if began["decision"] == "replay":
            receipt = intent.get("receipt") or {}
            execution_id = receipt.get("execution_id")
            if not execution_id:
                raise BridgeUncertain("recorded_execution_missing")
            record = self.runner.get(execution_id)["record"]
            if record["request_digest"] != receipt.get("request_digest"):
                raise BridgeUncertain("replay_receipt_mismatch")
        else:
            attempt = intent.get("attempt_id")
            if not attempt:
                raise BridgeUncertain("attempt_identity_missing")
            execution_id = (
                "go_"
                + hashlib.sha256(
                    (self.workspace + "|" + intent["id"] + "|" + attempt).encode()
                ).hexdigest()[:50]
            )
            sandbox = GoSandbox(
                self.socket,
                self.image,
                workspace_id=self.workspace,
                execution_id=execution_id,
                ownership_epoch=self.claim["lease_epoch"],
                authorization_context=intent["id"],
                deadline=deadline,
                check_ownership=self.check,
            )
            try:
                sandbox.run(code, fixtures, limits or Limits())
                record = self.runner.get(execution_id)["record"]
            except Exception as exc:
                # Best-effort immutable uncertainty report; never retry dispatch or choose Python.
                try:
                    self.call(
                        "POST",
                        f"/v1/dispatch/{intent['id']}/complete",
                        {
                            **self.bound,
                            "attempt_id": attempt,
                            "outcome": "uncertain",
                            "receipt": {
                                "execution_id": execution_id,
                                "reason": "execution_unconfirmed",
                            },
                        },
                    )
                except (AuthorityRejected, BridgeUncertain):
                    pass
                raise BridgeUncertain(
                    execution_id + ": execution requires reconciliation"
                ) from exc
            outcome = "succeeded" if record["status"] == "succeeded" else "uncertain"
            self.call(
                "POST",
                f"/v1/dispatch/{intent['id']}/complete",
                {
                    **self.bound,
                    "attempt_id": attempt,
                    "outcome": outcome,
                    "receipt": {
                        "execution_id": execution_id,
                        "request_digest": record["request_digest"],
                        "business_outcome_verified": False,
                    },
                },
            )
            if outcome == "uncertain":
                raise BridgeUncertain(execution_id + ": runner outcome uncertain")
        self.call(
            "POST",
            "/v1/executions/facts",
            {
                **self.bound,
                "kind": "exit",
                "facts": {
                    "execution_id": execution_id,
                    "exit_code": record["exit_code"],
                    "request_digest": record["request_digest"],
                },
            },
        )
        artifact = self.publish(execution_id, record)
        self.check()
        return {
            "execution_id": execution_id,
            "sandbox": self.result(record),
            "artifact": artifact,
        }


class GoAvailability:
    mode = "go"

    def __init__(self, settings, workspace_id):
        self.settings, self.workspace_id = settings, workspace_id

    def configuration(self):
        value = json.loads(self.settings.go_runners).get(self.workspace_id)
        if not isinstance(value, dict):
            raise ValueError("go_runner_not_configured_for_workspace")
        for name in (
            "socket",
            "incarnation",
            "image",
            "control_url",
            "operator_key",
            "policy_id",
        ):
            if not value.get(name):
                raise ValueError("go_runner_configuration_incomplete")
        return value

    def available(self):
        try:
            from ._go.client import Runner

            if len(self.settings.execution_secret) < 32:
                return False, "execution_authority_unconfigured"
            config = self.configuration()
            health = Runner(config["socket"]).call("GET", "/v1/health")
            if health["instance_id"] != config["incarnation"]:
                return False, "go_runner_incarnation_mismatch"
            return bool(health["enabled"] and health["ready"]), "go_runner_ready"
        except (OSError, ValueError, ImportError, KeyError):
            return False, "go_runner_unavailable_or_unconfigured"


class GovernedGoSandbox(GoAvailability):
    def __init__(self, settings, job):
        super().__init__(settings, job["workspace_id"])
        self.job = job

    def run(self, code, fixtures, limits):
        from .executions import token_for

        c = self.configuration()
        j = self.job
        # Trusted Python worker ONLY. The token, not the master secret, enters the bridge.
        claim = {
            "job_id": j["id"],
            "worker_id": j["lease_owner"],
            "lease_epoch": j["lease_epoch"],
        }
        token = token_for(
            self.settings.execution_secret,
            j["workspace_id"],
            j["id"],
            j["lease_owner"],
            j["lease_epoch"],
        )
        bridge = GoBridge(
            c["control_url"],
            c["operator_key"],
            token,
            j["workspace_id"],
            claim,
            c["socket"],
            c["incarnation"],
            c["image"],
        )
        args = bridge.workload_identity(code, fixtures)
        logical = "reproduction-" + j["id"]
        authorization = bridge.call(
            "POST",
            "/v1/action-requests",
            {
                "policy_id": c["policy_id"],
                "tool": "execute_harness",
                "environment": c.get("environment", "staging"),
                "provider": "go_runner",
                "args": args,
                "execution_ref": j["id"],
            },
            idempotency_key=logical,
        )
        if authorization["status"] not in ("allowed", "approved", "consumed"):
            raise AuthorityRejected("execution_policy_requires_approval_or_denied", 403)
        operation = {
            "op_id": logical,
            "tool": "execute_harness",
            "provider": "go_runner",
            "environment": c.get("environment", "staging"),
            "args": args,
            "authorization_id": authorization["id"],
        }
        result = bridge.execute(
            code,
            fixtures,
            operation,
            deadline_seconds=c.get("deadline_seconds", 600),
            limits=limits,
        )
        return result["sandbox"]
