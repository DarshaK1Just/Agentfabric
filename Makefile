UV := ./.tools/uv/uv

.PHONY: sync lint typecheck test verify demo benchmark

sync:
	$(UV) sync --locked --all-groups

lint:
	$(UV) run ruff check .

typecheck:
	$(UV) run mypy src tests benchmarks

test:
	$(UV) run pytest -q

verify: sync lint typecheck test

demo:
	$(UV) run python -m agentfabric.demo --db .agentfabric-demo.db

benchmark:
	$(UV) run python benchmarks/s01_runtime.py --db .agentfabric-benchmark.db --samples 100 --warmup 10
