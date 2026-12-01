.DEFAULT_GOAL := verify

PYTHON ?= python3
BENCHMARK_OUTPUT ?= $(shell mktemp -d /tmp/agentfabric-benchmark.XXXXXX)
BENCHMARK_REPETITIONS ?= 3
BENCHMARK_RUNS ?= 100
BENCHMARK_WARMUP ?= 10

.PHONY: verify test compile demo benchmark

# No pip install, live provider, or third-party runtime package is required.
# Keep verify sequential even when make is called with -j.
verify:
	$(PYTHON) -m unittest discover -s tests -v
	$(PYTHON) -m compileall -q agentfabric examples benchmarks tests

test:
	$(PYTHON) -m unittest discover -s tests -v

compile:
	$(PYTHON) -m compileall -q agentfabric examples benchmarks tests

demo:
	$(PYTHON) -m examples.durable_demo
	$(PYTHON) -m examples.reference_workloads

benchmark:
	$(PYTHON) -m benchmarks.local_runtime --output "$(BENCHMARK_OUTPUT)" --repetitions $(BENCHMARK_REPETITIONS) --runs $(BENCHMARK_RUNS) --warmup $(BENCHMARK_WARMUP)

# ---- Studio (optional extra: pip install -e '.[studio]' or uv pip install -r requirements-studio.lock)
.PHONY: openapi studio-test

openapi:
	$(PYTHON) -m agentfabric.studio openapi --output docs/openapi.json

studio-test:
	AGENTFABRIC_REQUIRE_FULL=1 $(PYTHON) -m unittest discover -s studio_tests -t . -v
