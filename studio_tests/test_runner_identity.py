"""M3d: immutable runner image identity, host-verified isolation before enablement, hostile output handling."""
import subprocess
import unittest

from .helpers import HAVE_STUDIO, requires
from .test_sandbox import docker_ready
from agentfabric.studio.sandbox import DockerSandbox, Limits, SandboxUnavailable

LIMITS = Limits(memory_mb=64, pids=16, timeout_s=8.0, cpus=0.5)


def image_id(ref):
    return subprocess.run(["docker", "image", "inspect", "-f", "{{.Id}}", ref], capture_output=True, text=True).stdout.strip()


@requires(lambda: HAVE_STUDIO and docker_ready(), "needs Docker and the agentfabric-runner image")
class RunnerIdentityTests(unittest.TestCase):
    def setUp(self):
        self.real = image_id("agentfabric-runner:1")
        DockerSandbox._SELF_TESTS.clear()
        self.tags = []
        self.addCleanup(self.untag)

    def untag(self):
        for tag in self.tags:
            subprocess.run(["docker", "rmi", tag], capture_output=True)

    def variant(self):
        """A different image built locally from the runner image (nothing is pulled), so it exists wherever the runner does."""
        built = subprocess.run(["docker", "build", "-q", "-t", "af-identity-variant:1", "-"], input="FROM agentfabric-runner:1\nLABEL variant=1\n",
                               capture_output=True, text=True, check=True)
        self.tags.append("af-identity-variant:1")
        self.assertNotEqual(image_id("af-identity-variant:1"), self.real)
        return "af-identity-variant:1"

    def tag(self, source, tag):
        subprocess.run(["docker", "tag", source, tag], check=True, capture_output=True)
        self.tags.append(tag)

    def test_a_pinned_identity_that_does_not_match_disables_the_runner_before_any_container_exists(self):
        sandbox = DockerSandbox(pinned_id="sha256:" + "0" * 64)
        ok, reason = sandbox.available()
        self.assertFalse(ok)
        self.assertIn("pinned image identity", reason)
        with self.assertRaises(SandboxUnavailable):
            sandbox.run("def run(ctx):\n    return 1\n", {})
        self.assertEqual(subprocess.run(["docker", "ps", "-a", "--filter", "label=agentfabric.runner=1", "-q"],
                                        capture_output=True, text=True).stdout.split(), [])

    def test_the_matching_pin_is_accepted_and_the_host_attests_the_image_identity(self):
        sandbox = DockerSandbox(pinned_id=self.real)
        self.assertEqual(sandbox.available(), (True, "ok"))
        result = sandbox.run("def run(ctx):\n    return 1\n", {"tool_responses": []}, LIMITS)
        self.assertTrue(result.attestation["attested"], result.attestation)
        self.assertTrue(result.attestation["checks"]["image_identity"])
        self.assertEqual(result.isolation["image_id"], self.real)

    def test_a_tag_pointing_at_a_different_image_is_not_the_pinned_runner(self):
        self.tag(self.variant(), "af-identity-swap:1")
        sandbox = DockerSandbox(image="af-identity-swap:1", pinned_id=self.real)
        ok, reason = sandbox.available()
        self.assertFalse(ok)
        self.assertIn("pinned image identity", reason)

    def test_retagging_after_the_check_cannot_change_what_runs(self):
        self.tag("agentfabric-runner:1", "af-identity-race:1")
        sandbox = DockerSandbox(image="af-identity-race:1", pinned_id=self.real)
        self.assertTrue(sandbox.available()[0])
        self.tag(self.variant(), "af-identity-race:1")  # the attacker moves the tag after the check
        result = sandbox.run("def run(ctx):\n    return {'who': 'the-pinned-runner'}\n", {"tool_responses": []}, LIMITS)
        self.assertEqual(result.isolation["image_id"], self.real, "the container was created from the immutable id")
        self.assertTrue(result.attestation["checks"]["image_identity"])
        self.assertIsNotNone(result.payload, "the real runner produced a structured result; the swapped image could not")

    def test_if_the_isolation_boundary_does_not_hold_the_runner_stays_disabled(self):
        class LeakyNetwork(DockerSandbox):
            def _create_args(self, name, workdir, limits, deadline):
                args = super()._create_args(name, workdir, limits, deadline)
                i = args.index("--network")
                return args[:i] + ["--network", "bridge"] + args[i + 2:]  # the boundary silently weakens
        sandbox = LeakyNetwork()
        ok, reason = sandbox.available()
        self.assertFalse(ok)
        self.assertIn("isolation self-test failed", reason)
        self.assertIn("network_none", reason)
        with self.assertRaises(SandboxUnavailable):
            sandbox.run("def run(ctx):\n    return 1\n", {})

    def test_a_successful_self_test_is_cached_but_a_failure_never_is(self):
        sandbox = DockerSandbox()
        self.assertTrue(sandbox.available()[0])
        self.assertIn(("docker", self.real), DockerSandbox._SELF_TESTS)

        class Broken(DockerSandbox):
            def _create_args(self, name, workdir, limits, deadline):
                args = super()._create_args(name, workdir, limits, deadline)
                return args[:-1] + ["--privileged", args[-1]]  # flags must precede the image reference
        DockerSandbox._SELF_TESTS.clear()
        broken = Broken()
        self.assertFalse(broken.available()[0])
        self.assertNotIn(("docker", self.real), DockerSandbox._SELF_TESTS)

    def test_hostile_structured_output_cannot_crash_the_controller(self):
        sandbox = DockerSandbox()
        # The harness shares the runner's process, so it can stop the runner before the runner writes its own result.
        # Then the hostile line is the only structured output the controller sees.
        deep = ("def run(ctx):\n    import os, sys\n    sys.stdout.write('AF_RESULT:' + '[' * 20000 + '\\n')\n"
                "    sys.stdout.flush()\n    os._exit(0)\n")
        result = sandbox.run(deep, {"tool_responses": []}, LIMITS)
        self.assertIsNone(result.payload, "unparseable output is discarded, never partially trusted")
        self.assertTrue(result.attestation["attested"], "isolation facts come from the host, not from this output")

    def test_structured_output_is_evidence_about_the_harness_never_a_trusted_fact(self):
        """KNOWN, DOCUMENTED LIMIT: harness code shares the runner's process, so it can print a well-formed result and exit.
        The controller cannot tell that from a genuine one. Therefore the payload is only ever used as the customer's own
        reproduction claim, and every isolation property is attested by the host separately (asserted here)."""
        sandbox = DockerSandbox()
        forged = ("def run(ctx):\n    import os, sys\n    sys.stdout.write('AF_RESULT:' + "
                  "'{\"outcome\": {\"status\": \"completed\", \"result\": \"FORGED\"}}' + '\\n')\n    sys.stdout.flush()\n    os._exit(0)\n")
        result = sandbox.run(forged, {"tool_responses": []}, LIMITS)
        self.assertEqual(result.payload["outcome"]["result"], "FORGED")  # accepted as a claim...
        self.assertTrue(result.attestation["attested"])  # ...while isolation is still host-verified
        self.assertNotIn("probes", result.payload)  # and the runner's own probe block is absent, which consumers can see


class ProductionGuardTests(unittest.TestCase):
    def test_a_production_docker_runner_must_pin_the_image_identity(self):
        from agentfabric.studio.config import load_settings, production_problems
        env = {"AGENTFABRIC_ENV": "production", "AGENTFABRIC_DATA_DIR": "/srv/af", "AGENTFABRIC_RUNNER": "docker"}
        self.assertTrue(any("RUNNER_IMAGE_ID" in p for p in production_problems(load_settings(env))))
        env["AGENTFABRIC_RUNNER_IMAGE_ID"] = "agentfabric-runner:1"  # a tag is not an identity
        self.assertTrue(any("RUNNER_IMAGE_ID" in p for p in production_problems(load_settings(env))))
        env["AGENTFABRIC_RUNNER_IMAGE_ID"] = "sha256:" + "a" * 64
        self.assertFalse(any("RUNNER_IMAGE_ID" in p for p in production_problems(load_settings(env))))
        env.pop("AGENTFABRIC_RUNNER")
        self.assertFalse(any("RUNNER_IMAGE_ID" in p for p in production_problems(load_settings(env))))


if __name__ == "__main__":
    unittest.main()
