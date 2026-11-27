from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st

from agentfabric import runtime_contract as public_runtime_contract
from agentfabric.runtime_contract import RuntimeContract, runtime_contract


def test_runtime_contract_has_stable_s00_identity() -> None:
    assert runtime_contract() == RuntimeContract(
        project="agentfabric",
        stage="S00",
        python_requires=">=3.11,<3.12",
    )


def test_runtime_contract_is_importable_from_installed_package() -> None:
    assert public_runtime_contract().project == "agentfabric"


@given(st.integers(min_value=0, max_value=100))
def test_runtime_contract_is_deterministic(repetitions: int) -> None:
    observed = [runtime_contract() for _ in range(repetitions + 1)]

    assert all(contract == observed[0] for contract in observed)
