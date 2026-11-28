from __future__ import annotations

import json
import os
import subprocess
import sys
import threading

import pytest

from agentfabric.postgres_journal import CapacityExceeded, PostgresJournal, RetryBudgetExhausted

requires_postgres = pytest.mark.skipif(
    "AGENTFABRIC_S02_DSN" not in os.environ,
    reason="requires disposable S02 PostgreSQL",
)


@requires_postgres
def test_postgres_journal_appends_event_and_checkpoint_atomically() -> None:
    journal = PostgresJournal(os.environ["AGENTFABRIC_S02_DSN"])
    journal.reset_for_test()
    fence = journal.claim("workflow", "worker-a", 10)
    journal.fenced_append(
        "workflow", fence, 1, '{"type":"workflow_started"}', '{"logical_time":1}'
    )
    assert tuple(json.loads(item) for item in journal.events("workflow")) == (
        {"type": "workflow_started"},
    )
    assert json.loads(journal.checkpoint("workflow") or "null") == {"logical_time": 1}


@requires_postgres
def test_newer_fence_rejects_stale_owner_write() -> None:
    journal = PostgresJournal(os.environ["AGENTFABRIC_S02_DSN"])
    journal.reset_for_test()
    first = journal.claim("workflow", "worker-a", 1)
    with pytest.raises(ValueError, match="already leased"):
        journal.claim("workflow", "worker-b", 1)
    second = journal.force_claim_for_test("workflow", "worker-b", 1)
    assert second > first
    with pytest.raises(ValueError, match="stale fence"):
        journal.fenced_append("workflow", first, 1, '{"type":"stale"}', '{"logical_time":1}')


@requires_postgres
def test_queue_claim_and_outbox_intent_are_fenced_and_idempotent() -> None:
    journal = PostgresJournal(os.environ["AGENTFABRIC_S02_DSN"])
    journal.reset_for_test()
    journal.enqueue("workflow")
    claim = journal.claim_next("worker-a", 10)
    assert claim == ("workflow", 1)
    assert journal.claim_next("worker-b", 10) is None
    journal.authorize_effect("workflow", 1, "effect-key", '{"action":"fake"}')
    journal.authorize_effect("workflow", 1, "effect-key", '{"action":"fake"}')
    assert journal.outbox("workflow") == ('{"action": "fake"}',)


@requires_postgres
def test_failed_event_insert_rolls_back_checkpoint_update() -> None:
    journal = PostgresJournal(os.environ["AGENTFABRIC_S02_DSN"])
    journal.reset_for_test()
    fence = journal.claim("workflow", "worker-a", 10)
    journal.fenced_append(
        "workflow", fence, 1, '{"type":"workflow_started"}', '{"logical_time":1}'
    )

    with pytest.raises(ValueError, match="contiguous"):
        journal.fenced_append(
            "workflow", fence, 1, '{"type":"duplicate"}', '{"logical_time":2}'
        )

    assert journal.events("workflow") == ('{"type": "workflow_started"}',)
    assert journal.checkpoint("workflow") == '{"logical_time": 1}'


@requires_postgres
def test_only_one_connection_claims_a_queued_workflow() -> None:
    dsn = os.environ["AGENTFABRIC_S02_DSN"]
    seed = PostgresJournal(dsn)
    seed.reset_for_test()
    seed.enqueue("workflow")
    ready = threading.Barrier(2)
    results: list[tuple[str, int] | None] = []

    def claim(owner: str) -> None:
        journal = PostgresJournal(dsn)
        ready.wait()
        results.append(journal.claim_next(owner, 10))

    first = threading.Thread(target=claim, args=("worker-a",))
    second = threading.Thread(target=claim, args=("worker-b",))
    first.start()
    second.start()
    first.join()
    second.join()

    assert sorted(results, key=lambda result: result is None) == [("workflow", 1), None]


@requires_postgres
def test_conflicting_effect_intent_is_rejected_and_result_is_single_assignment() -> None:
    journal = PostgresJournal(os.environ["AGENTFABRIC_S02_DSN"])
    journal.reset_for_test()
    fence = journal.claim("workflow", "worker-a", 10)
    journal.authorize_effect("workflow", fence, "effect-key", '{"action":"fake"}')

    with pytest.raises(ValueError, match="conflicts"):
        journal.authorize_effect("workflow", fence, "effect-key", '{"action":"different"}')

    journal.record_effect_result("workflow", fence, "effect-key", '{"status":"succeeded"}')
    journal.record_effect_result("workflow", fence, "effect-key", '{"status":"succeeded"}')
    with pytest.raises(ValueError, match="conflicts"):
        journal.record_effect_result("workflow", fence, "effect-key", '{"status":"failed"}')
    assert journal.pending_effects("workflow") == ()


@requires_postgres
def test_stale_owner_cannot_record_effect_result_after_fence_changes() -> None:
    journal = PostgresJournal(os.environ["AGENTFABRIC_S02_DSN"])
    journal.reset_for_test()
    first = journal.claim("workflow", "worker-a", 10)
    journal.authorize_effect("workflow", first, "effect-key", '{"action":"fake"}')
    second = journal.force_claim_for_test("workflow", "worker-b", 10)

    with pytest.raises(ValueError, match="stale fence"):
        journal.record_effect_result("workflow", first, "effect-key", '{"status":"succeeded"}')
    assert journal.pending_effects("workflow") == ("effect-key",)
    journal.record_effect_result("workflow", second, "effect-key", '{"status":"observed"}')


@requires_postgres
def test_process_death_after_intent_leaves_effect_pending_for_reconciliation() -> None:
    dsn = os.environ["AGENTFABRIC_S02_DSN"]
    journal = PostgresJournal(dsn)
    journal.reset_for_test()
    fence = journal.claim("workflow", "worker-a", 10)
    script = "\n".join(
        (
            "import os",
            "from agentfabric.postgres_journal import PostgresJournal",
            "journal = PostgresJournal(os.environ['AGENTFABRIC_S02_DSN'])",
            "journal.authorize_effect('workflow', int(os.environ['FENCE']), 'effect-key', "
            "'{\\\"action\\\":\\\"fake\\\"}')",
            "os._exit(17)",
        )
    )
    environment = {**os.environ, "AGENTFABRIC_S02_DSN": dsn, "FENCE": str(fence)}
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        env=environment,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 17
    restarted = PostgresJournal(dsn)
    assert restarted.pending_effects("workflow") == ("effect-key",)


@requires_postgres
def test_process_death_after_result_preserves_completed_effect_fact() -> None:
    dsn = os.environ["AGENTFABRIC_S02_DSN"]
    journal = PostgresJournal(dsn)
    journal.reset_for_test()
    fence = journal.claim("workflow", "worker-a", 10)
    script = "\n".join(
        (
            "import os",
            "from agentfabric.postgres_journal import PostgresJournal",
            "journal = PostgresJournal(os.environ['AGENTFABRIC_S02_DSN'])",
            "journal.authorize_effect('workflow', int(os.environ['FENCE']), 'effect-key', "
            "'{\\\"action\\\":\\\"fake\\\"}')",
            "journal.record_effect_result('workflow', int(os.environ['FENCE']), 'effect-key', "
            "'{\\\"status\\\":\\\"succeeded\\\"}')",
            "os._exit(18)",
        )
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        env={**os.environ, "AGENTFABRIC_S02_DSN": dsn, "FENCE": str(fence)},
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 18
    restarted = PostgresJournal(dsn)
    assert restarted.pending_effects("workflow") == ()


@requires_postgres
def test_queue_capacity_is_bounded_without_rejecting_identical_submission() -> None:
    journal = PostgresJournal(os.environ["AGENTFABRIC_S02_DSN"], queue_capacity=1)
    journal.reset_for_test()
    journal.enqueue("workflow-a")
    journal.enqueue("workflow-a")

    with pytest.raises(CapacityExceeded):
        journal.enqueue("workflow-b")


@requires_postgres
def test_only_current_fence_can_renew_a_database_time_lease() -> None:
    journal = PostgresJournal(os.environ["AGENTFABRIC_S02_DSN"])
    journal.reset_for_test()
    first = journal.claim("workflow", "worker-a", 10)
    assert journal.renew("workflow", first, 10) == first
    second = journal.force_claim_for_test("workflow", "worker-b", 10)

    with pytest.raises(ValueError, match="stale fence"):
        journal.renew("workflow", first, 10)
    assert journal.renew("workflow", second, 10) == second


@requires_postgres
def test_nonpositive_lease_duration_is_rejected_before_database_mutation() -> None:
    journal = PostgresJournal(os.environ["AGENTFABRIC_S02_DSN"])
    journal.reset_for_test()

    with pytest.raises(ValueError, match="lease duration"):
        journal.claim("workflow", "worker-a", 0)
    with pytest.raises(ValueError, match="lease duration"):
        journal.claim("workflow", "worker-a", -1)
    with pytest.raises(ValueError, match="lease duration"):
        journal.claim_next("worker-a", 0)
    assert journal.claim("workflow", "worker-a", 10) == 1
    with pytest.raises(ValueError, match="lease duration"):
        journal.renew("workflow", 1, 0)


@requires_postgres
def test_independent_process_workers_dequeue_only_one_durable_claim() -> None:
    dsn = os.environ["AGENTFABRIC_S02_DSN"]
    journal = PostgresJournal(dsn)
    journal.reset_for_test()
    journal.enqueue("workflow")
    script = "\n".join(
        (
            "import os",
            "from agentfabric.postgres_journal import PostgresJournal",
            "claim = PostgresJournal(os.environ['AGENTFABRIC_S02_DSN']).claim_next(",
            "    os.environ['WORKER'], 10)",
            "print(repr(claim), flush=True)",
        )
    )
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", script],
            env={**os.environ, "AGENTFABRIC_S02_DSN": dsn, "WORKER": worker},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for worker in ("worker-a", "worker-b")
    ]
    observed = [process.communicate(timeout=10) for process in processes]

    assert all(process.returncode == 0 for process in processes)
    assert sorted(stdout.strip() for stdout, _ in observed) == ["('workflow', 1)", "None"]


@requires_postgres
def test_fenced_retry_is_durable_idempotent_and_bounded() -> None:
    journal = PostgresJournal(os.environ["AGENTFABRIC_S02_DSN"])
    journal.reset_for_test()
    first = journal.claim("workflow", "worker-a", 10)

    assert journal.schedule_retry("workflow", first, 0, max_attempts=1) == 1
    assert journal.schedule_retry("workflow", first, 0, max_attempts=1) == 1
    second_claim = journal.claim_next("worker-b", 10)
    assert second_claim == ("workflow", first + 1)

    with pytest.raises(RetryBudgetExhausted):
        journal.schedule_retry("workflow", second_claim[1], 0, max_attempts=1)
