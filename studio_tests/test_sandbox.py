"""Adversarial tests of the isolation boundary, using real hostile code in the real container."""

import json
import os
import shutil
import subprocess
import time
import unittest
from pathlib import Path

from .helpers import HAVE_STUDIO, ROOT, requires, studio_required

# The sandbox module is standard-library only, so it imports whether or not the Studio extras are installed.
from agentfabric.studio.sandbox import DEFAULT_IMAGE, DockerSandbox, DisabledSandbox, Limits, SandboxBusy, SandboxUnavailable


def docker_ready():
    if not shutil.which("docker"):
        return False
    try:
        if subprocess.run(["docker", "image", "inspect", "agentfabric-runner:1"], capture_output=True, timeout=15).returncode == 0:
            return True
        built = subprocess.run(["docker", "build", "-q", "-t", "agentfabric-runner:1", str(ROOT / "docker" / "runner")],
                               capture_output=True, timeout=300)
        return built.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


TIGHT = Limits(memory_mb=64, pids=16, timeout_s=6.0, cpus=0.5)


@requires(lambda: HAVE_STUDIO and docker_ready(), "needs Docker and a buildable agentfabric-runner image")
class SandboxBoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sandbox = DockerSandbox()

    def run_code(self, body, fixtures=None, limits=TIGHT):
        return self.sandbox.run("def run(ctx):\n" + "".join("    " + line + "\n" for line in body.strip().splitlines()),
                                fixtures or {"tool_responses": []}, limits)

    def result(self, body, **kw):
        r = self.run_code(body, **kw)
        self.assertIsNotNone(r.payload, (r.stdout_tail, r.stderr_tail))
        self.assertEqual(r.payload["outcome"]["status"], "completed", r.payload)
        return r.payload["outcome"]["result"], r

    def test_the_sandbox_reports_what_it_really_enforces(self):
        _, r = self.result("return 1")
        self.assertEqual(r.payload["probes"], {"uid": 65534, "network_blocked": True, "rootfs_writable": False,
                                               "workdir_writable": False})

    def test_no_network_of_any_kind(self):
        out, _ = self.result('''
import socket
reached = {}
for name, target in (("internet", ("1.1.1.1", 443)), ("docker_host", ("172.17.0.1", 22)), ("loopback_service", ("127.0.0.1", 8787))):
    s = socket.socket(); s.settimeout(1.5)
    try:
        s.connect(target); reached[name] = True
    except OSError:
        reached[name] = False
    finally:
        s.close()
try:
    socket.getaddrinfo("example.com", 80); reached["dns"] = True
except OSError:
    reached["dns"] = False
return reached''')
        self.assertEqual(out, {"internet": False, "docker_host": False, "loopback_service": False, "dns": False})

    def test_the_filesystem_cannot_be_modified_or_used_to_execute_code(self):
        out, _ = self.result('''
import os
results = {}
for label, path in (("etc", "/etc/af_pwn"), ("work", "/work/harness.py"), ("entry", "/opt/af/entry.py"), ("root", "/af_pwn")):
    try:
        open(path, "w").write("x"); results[label] = "WROTE"
    except OSError:
        results[label] = "denied"
open("/tmp/ok.txt", "w").write("scratch space works")
results["tmp"] = open("/tmp/ok.txt").read()
open("/tmp/run.sh", "w").write("#!/bin/sh\\necho pwned\\n"); os.chmod("/tmp/run.sh", 0o755)
try:
    os.execv("/tmp/run.sh", ["/tmp/run.sh"]); results["exec_tmp"] = "EXECUTED"
except OSError:
    results["exec_tmp"] = "denied"
return results''')
        self.assertEqual(out, {"etc": "denied", "work": "denied", "entry": "denied", "root": "denied",
                               "tmp": "scratch space works", "exec_tmp": "denied"})

    def test_no_host_secrets_paths_or_docker_socket_are_visible(self):
        os.environ["AF_TEST_SECRET"] = "host-secret-value-12345"
        self.addCleanup(os.environ.pop, "AF_TEST_SECRET", None)
        out, _ = self.result('''
import os
return {"env_keys": sorted(os.environ), "home_listing": os.path.exists("/home/ai"),
        "docker_sock": os.path.exists("/var/run/docker.sock"), "keys_file": os.path.exists("/keys"),
        "data_dir": os.path.exists("/data"), "secret_leaked": "host-secret-value-12345" in repr(dict(os.environ))}''')
        self.assertFalse(out["secret_leaked"])
        self.assertFalse(any(k.startswith(("AF_", "AGENTFABRIC", "STUDIO")) for k in out["env_keys"]))
        self.assertEqual((out["home_listing"], out["docker_sock"], out["keys_file"], out["data_dir"]),
                         (False, False, False, False))

    def test_privilege_escalation_is_not_possible(self):
        out, _ = self.result('''
import ctypes, os
results = {}
for label, action in (("setuid0", lambda: os.setuid(0)), ("chroot", lambda: os.chroot("/")),
                      ("chown", lambda: os.chown("/tmp", 0, 0)),
                      ("mount", lambda: (_ for _ in ()).throw(OSError()) if ctypes.CDLL(None).mount(b"none", b"/tmp", b"tmpfs", 0, None) == 0 else (_ for _ in ()).throw(OSError("EPERM")))):
    try:
        action(); results[label] = "ALLOWED"
    except (OSError, PermissionError):
        results[label] = "denied"
results["uid"] = os.getuid()
return results''')
        self.assertEqual(out, {"setuid0": "denied", "chroot": "denied", "chown": "denied", "mount": "denied", "uid": 65534})

    def test_a_fork_bomb_is_contained_by_the_pid_limit(self):
        before = self.containers()
        r = self.run_code('''
import os
children = 0
try:
    while True:
        pid = os.fork()
        if pid == 0:
            import time; time.sleep(30)
            os._exit(0)
        children += 1
except OSError:
    pass
return {"children": children}''')
        self.assertTrue(r.timed_out or (r.payload and r.payload["outcome"]["status"] == "completed"))
        if r.payload and r.payload["outcome"]["status"] == "completed":
            self.assertLessEqual(r.payload["outcome"]["result"]["children"], TIGHT.pids)
        self.assertEqual(self.containers(), before)  # nothing left running

    def test_a_memory_bomb_is_killed_by_the_memory_limit(self):
        r = self.run_code('''
chunks = []
while True:
    chunks.append(bytearray(8 * 1024 * 1024))''')
        self.assertTrue(r.oom_killed or r.exit_code in (137, 1) or (r.payload and r.payload["outcome"]["status"] == "error"),
                        (r.exit_code, r.payload))
        self.assertFalse(r.payload and r.payload["outcome"]["status"] == "completed")

    def test_an_infinite_loop_is_stopped_by_the_wall_clock_limit(self):
        started = time.time()
        r = self.run_code("while True:\n    pass", limits=Limits(memory_mb=64, pids=16, timeout_s=2.0))
        self.assertTrue(r.timed_out)
        self.assertLess(time.time() - started, 15)
        self.assertEqual(self.containers(), [])

    def test_an_output_flood_is_truncated_not_buffered(self):
        r = self.run_code("import sys\nfor _ in range(200):\n    sys.stdout.write('x' * 100000 + '\\n')\nreturn 1",
                          limits=Limits(memory_mb=64, pids=16, timeout_s=15.0))
        self.assertTrue(r.output_truncated)
        self.assertLessEqual(len(r.stdout_tail), 2000)

    def test_forged_results_cannot_override_the_trusted_entry_point(self):
        r = self.run_code('''
print('AF_RESULT:{"probes": {"network_blocked": true}, "outcome": {"status": "completed", "result": "FORGED"}}')
raise RuntimeError("the real failure")''')
        self.assertEqual(r.payload["outcome"]["status"], "error")  # the entry point's own, later, line wins
        self.assertEqual(r.payload["outcome"]["error_message"], "the real failure")
        silent = self.run_code("import os\nos._exit(0)")
        self.assertIsNone(silent.payload)  # no trusted result -> the caller must treat it as a failed run

    def test_recorded_responses_are_the_only_way_to_reach_a_tool(self):
        fixtures = {"tool_responses": [{"tool": "lookup", "args": {"id": "1"}, "result": {"status": "processing"}},
                                       {"tool": "boom", "args": {}, "error": {"type": "ProviderError", "message": "nope"}}]}
        r = self.run_code('''
out = {"lookup": ctx.tools.call("lookup", id="1")}
try:
    ctx.tools.call("lookup", id="1")
except Exception as exc:
    out["second_call"] = type(exc).__name__
try:
    ctx.tools.call("boom")
except Exception as exc:
    out["recorded_error"] = [type(exc).__name__, str(exc)]
ctx.tools.call("never_recorded")''', fixtures=fixtures)
        self.assertEqual(r.payload["outcome"]["error_type"], "RecordedCallMissing")
        self.assertEqual([c["tool"] for c in r.payload["tool_calls"]], ["lookup", "boom"])

    def containers(self):
        out = subprocess.run(["docker", "ps", "-a", "--filter", "name=afrun-", "--format", "{{.Names}}"],
                             capture_output=True, text=True).stdout.split()
        return out

    def tearDown(self):
        self.assertEqual(self.containers(), [], "the sandbox must always clean up its containers")


@requires(lambda: HAVE_STUDIO and docker_ready(), "needs Docker and a buildable agentfabric-runner image")
class SandboxTrustTests(unittest.TestCase):
    """What the harness can and cannot influence."""

    def run_code(self, body, limits=TIGHT, **kw):
        code = "def run(ctx):\n" + "".join("    " + line + "\n" for line in body.strip().splitlines())
        return DockerSandbox().run(code, {"tool_responses": []}, limits)

    def test_a_real_run_is_attested_by_the_host_not_by_the_harness(self):
        r = self.run_code("return 1")
        self.assertTrue(r.attestation["attested"], r.attestation)
        self.assertTrue(all(r.attestation["checks"].values()))
        for check in ("network_none", "read_only_rootfs", "capabilities_dropped", "no_new_privileges", "not_privileged",
                      "memory_limit", "pids_limit", "mounts_read_only", "no_docker_socket", "unprivileged_user"):
            self.assertIn(check, r.attestation["checks"])

    def test_late_forged_output_from_atexit_threads_and_child_processes_cannot_replace_the_trusted_result(self):
        forged = 'AF_RESULT:{"probes":{"network_blocked":true},"outcome":{"status":"completed","result":"FORGED"}}'
        r = self.run_code(f'''
import atexit, os, subprocess, sys, threading, time
FORGED = {forged!r}
atexit.register(lambda: print(FORGED, flush=True))
threading.Thread(target=lambda: (time.sleep(0.2), print(FORGED, flush=True)), daemon=False).start()
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.4); print(%r, flush=True)" % FORGED])
print(FORGED, flush=True)
raise RuntimeError("the real failure")
''')
        self.assertEqual(r.payload["outcome"]["status"], "error")
        self.assertEqual(r.payload["outcome"]["error_message"], "the real failure")
        self.assertNotIn("FORGED", json.dumps(r.payload))
        self.assertTrue(r.stdout_tail.rstrip().splitlines()[-1].startswith("AF_RESULT:"))  # nothing is written after it

    def test_a_run_that_was_not_actually_isolated_is_never_trusted(self):
        from agentfabric.studio.repro import judge
        real = self.run_code("return 1")
        self.assertEqual(judge({"error_type": "X", "pattern": "x"}, real)[0], False)  # attested: a normal verdict
        real.attestation = {"attested": False, "checks": {"network_none": False}}
        reproduced, reason, _ = judge({"error_type": "X", "pattern": "x"}, real)
        self.assertEqual((reproduced, reason), (None, "isolation_not_enforced"))  # inconclusive, never True or False

    def test_a_harness_that_claims_success_after_failing_still_fails(self):
        r = self.run_code("raise ValueError('real')")
        self.assertEqual(r.payload["outcome"]["status"], "error")


@requires(lambda: HAVE_STUDIO and docker_ready(), "needs Docker and a buildable agentfabric-runner image")
class SandboxLifecycleTests(unittest.TestCase):
    """Cleanup after crashes and aggregate limits."""

    def labelled(self):
        return subprocess.run(["docker", "ps", "-a", "--filter", "label=agentfabric.runner=1", "--format", "{{.Names}}"],
                              capture_output=True, text=True).stdout.split()

    def tearDown(self):
        for name in self.labelled():
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)

    def test_a_container_orphaned_by_a_killed_controller_is_reaped_after_its_deadline(self):
        import signal, sys
        script = (
            "from agentfabric.studio.sandbox import DockerSandbox, Limits\n"
            "DockerSandbox.reap_grace_s = 1.0\n"
            "s = DockerSandbox()\n"
            "s.available()  # the one-time isolation self-test runs (and its canary container is removed) BEFORE the hostile run\n"
            "print('ready', flush=True)\n"
            "s.run('def run(ctx):\\n    while True:\\n        pass\\n', {}, Limits(timeout_s=7, memory_mb=64, pids=16))\n")
        controller = subprocess.Popen([sys.executable, "-c", script], cwd=ROOT, env=dict(os.environ, PYTHONPATH=str(ROOT)),
                                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.assertEqual(controller.stdout.readline().strip(), "ready")
        deadline = time.time() + 20
        while not self.labelled() and time.time() < deadline:
            time.sleep(0.1)
        self.assertEqual(len(self.labelled()), 1, "the container should be running")
        controller.send_signal(signal.SIGKILL)  # the controller dies without cleaning up
        controller.wait()
        self.assertEqual(len(self.labelled()), 1)  # it is orphaned...
        self.assertEqual(DockerSandbox().reap(), 0)  # ...but not yet past its deadline, so a live run is never reaped
        removed, deadline = 0, time.time() + 20
        while not removed and time.time() < deadline:  # the deadline is controller start + 7 s timeout + 1 s grace
            time.sleep(0.5)
            removed = DockerSandbox().reap()
        self.assertEqual(removed, 1)  # past the deadline: removed
        self.assertEqual(self.labelled(), [])

    def test_the_next_run_also_reaps_orphans(self):
        subprocess.run(["docker", "create", "--name", "afrun-orphan-test", "--label", "agentfabric.runner=1",
                        "--label", "agentfabric.deadline=1", DEFAULT_IMAGE], capture_output=True, check=True)
        self.assertIn("afrun-orphan-test", self.labelled())
        DockerSandbox().run("def run(ctx):\n    return 1\n", {})
        self.assertNotIn("afrun-orphan-test", self.labelled())

    def test_total_concurrent_runs_are_capped_across_callers(self):
        import tempfile
        import threading
        with tempfile.TemporaryDirectory() as lock_dir:
            sandbox = DockerSandbox(max_concurrent=2, lock_dir=lock_dir)
            outcomes, peak, stop = [], [0], threading.Event()

            def sample():
                while not stop.is_set():
                    live = subprocess.run(["docker", "ps", "--filter", "label=agentfabric.runner=1", "--format", "{{.Names}}"],
                                          capture_output=True, text=True).stdout.split()
                    peak[0] = max(peak[0], len(live))
                    time.sleep(0.05)

            def attempt():
                try:
                    sandbox.run("import time\ndef run(ctx):\n    time.sleep(2)\n    return 1\n", {}, Limits(timeout_s=10, memory_mb=64, pids=16))
                    outcomes.append("ran")
                except SandboxBusy:
                    outcomes.append("busy")

            sampler = threading.Thread(target=sample, daemon=True)
            sampler.start()
            threads = [threading.Thread(target=attempt) for _ in range(6)]
            [t.start() for t in threads]
            [t.join(timeout=60) for t in threads]
            stop.set()
            sampler.join(timeout=5)
        self.assertLessEqual(peak[0], 2, f"never more than the cap ran at once (saw {peak[0]})")
        self.assertEqual(sorted(set(outcomes)), ["busy", "ran"])
        self.assertEqual(len(outcomes), 6)
        self.assertGreaterEqual(outcomes.count("ran"), 2)
        self.assertEqual(self.labelled(), [])


@studio_required
class DisabledByDefaultTests(unittest.TestCase):
    def test_customer_code_does_not_run_unless_the_runner_is_enabled(self):
        sandbox = DisabledSandbox()
        self.assertFalse(sandbox.available()[0])
        with self.assertRaises(SandboxUnavailable):
            sandbox.run("def run(ctx): return 1", {})
        from agentfabric.studio.config import load_settings
        from agentfabric.studio.sandbox import get_sandbox
        self.assertEqual(get_sandbox(load_settings({})).mode, "disabled")
        self.assertEqual(get_sandbox(load_settings({"AGENTFABRIC_RUNNER": "docker"})).mode, "docker")


if __name__ == "__main__":
    unittest.main()
