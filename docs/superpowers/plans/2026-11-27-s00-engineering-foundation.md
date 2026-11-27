# S00 Engineering Foundation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Establish AgentFabric's reproducible Python 3.11 engineering baseline and durable S00 project context.

**Architecture:** A deliberately tiny pure-Python package exposes immutable runtime metadata for an offline smoke check. Tooling is configured in `pyproject.toml` and locked by uv; durable project documents define the staged architecture and constraints without implementing future-stage behavior.

**Tech Stack:** Python 3.11, uv, Ruff, mypy, pytest, Hypothesis, GitHub Actions.

**Spec:** `docs/superpowers/specs/2026-11-27-s00-engineering-foundation-design.md`

## Global Constraints

- Python version is exactly 3.11 for S00.
- Production dependencies remain empty.
- Tests, checks, and CI must operate without network credentials, an LLM, Docker, or a database.
- Source repositories identified in the reuse audit are reference-only until compatible licensing is verified.
- Do not implement S01 functionality.

## Review Focus

- An editable install must import the package without depending on the current directory.
- Runtime metadata must be deterministic across processes and hash seeds.
- Dependency resolution must be locked and CI must reject lock drift.
- Static checks must cover `src` and tests under Python 3.11.
- Project documents must not claim unmeasured benchmark or security outcomes.

## File Structure

- `pyproject.toml`: package metadata, build system, dependency groups, and tool settings.
- `.python-version`: canonical Python interpreter constraint for uv and CI.
- `src/agentfabric/runtime_contract.py`: minimal immutable offline metadata API.
- `src/agentfabric/__init__.py`: package export boundary.
- `tests/test_runtime_contract.py`: unit and property tests for the metadata API.
- `.github/workflows/ci.yml`: locked, offline validation sequence.
- root and `docs/` Markdown: persistent project and S00 audit/evidence records.

### Task 1: Package and reproducible tooling

**Files:**
- Create: `pyproject.toml`, `.python-version`, `src/agentfabric/__init__.py`, `src/agentfabric/runtime_contract.py`
- Create: `tests/test_runtime_contract.py`

**Interfaces:**
- Produces: `runtime_contract() -> RuntimeContract`, where `RuntimeContract` is an immutable dataclass with `project: str`, `stage: str`, and `python_requires: str`.

- [ ] **Step 1: Write the failing tests**

```python
def test_runtime_contract_has_stable_s00_identity() -> None:
    assert runtime_contract() == RuntimeContract("agentfabric", "S00", ">=3.11,<3.12")
```

Add a Hypothesis test proving repeated calls return an equal value for arbitrary
integer repetition counts.

- [ ] **Step 2: Run the test to verify it fails**

Run: `uv run pytest tests/test_runtime_contract.py -q`
Expected: FAIL because the package and function do not exist.

- [ ] **Step 3: Implement the minimum metadata API and project configuration**

Set the build backend to `uv_build`, configure Ruff and strict mypy, and define
only `pytest`, `hypothesis`, `ruff`, and `mypy` in the development dependency
group.

- [ ] **Step 4: Lock and install dependencies**

Run: `uv lock && uv sync --locked --all-groups`
Expected: a committed `uv.lock` and a successful environment sync.

- [ ] **Step 5: Run the unit test to verify it passes**

Run: `uv run pytest tests/test_runtime_contract.py -q`
Expected: PASS.

### Task 2: CI and durable project context

**Files:**
- Create: `.github/workflows/ci.yml`, `AGENTS.md`, `GOALS.md`, `PLANS.md`, `STATUS.md`
- Create: `docs/ARCHITECTURE.md`, `docs/REUSE_AUDIT.md`, `docs/RESEARCH.md`, `docs/THREAT_MODEL.md`, `docs/adr/0001-s00-foundation.md`, `reports/stage-00.md`

**Interfaces:**
- Consumes: Task 1's `uv` commands and `RuntimeContract` import path.
- Produces: one documented, CI-executable validation contract.

- [ ] **Step 1: Write a failing CI-shape test**

```python
def test_runtime_contract_is_importable_from_installed_package() -> None:
    assert runtime_contract().project == "agentfabric"
```

- [ ] **Step 2: Run the test to verify it fails before the export is added**

Run: `uv run pytest tests/test_runtime_contract.py::test_runtime_contract_is_importable_from_installed_package -q`
Expected: FAIL because `agentfabric.__init__` does not export the contract.

- [ ] **Step 3: Add CI and project context documents**

CI runs `uv sync --locked --all-groups`, `uv run ruff check .`, `uv run mypy src tests`, and `uv run pytest -q`. Documents record the source audit, threat boundaries, stage gates, actual commands, and limitations.

- [ ] **Step 4: Export the public API and verify the focused test passes**

Run: `uv run pytest tests/test_runtime_contract.py::test_runtime_contract_is_importable_from_installed_package -q`
Expected: PASS.

- [ ] **Step 5: Run the full quality gate**

Run: `uv run ruff check . && uv run mypy src tests && uv run pytest -q`
Expected: all commands exit zero.

### Task 3: Evidence review and documentation closeout

**Files:**
- Modify: `STATUS.md`, `reports/stage-00.md`

**Interfaces:**
- Consumes: Task 1 and Task 2 verification output.
- Produces: a dated PASS/FAIL/BLOCKED S00 report with commands, results, limitations, and next-stage boundary.

- [ ] **Step 1: Collect actual verification output**

Run: `uv lock --check && uv sync --locked --all-groups && uv run ruff check . && uv run mypy src tests && uv run pytest -q`
Expected: all commands exit zero.

- [ ] **Step 2: Write evidence-only status updates**

Record command outcomes, package versions from the lockfile, environment observations, source audit commit SHAs, and limitations without asserting unmeasured performance or security properties.

- [ ] **Step 3: Re-run the full quality gate**

Run: `uv lock --check && uv run ruff check . && uv run mypy src tests && uv run pytest -q`
Expected: all commands exit zero.
