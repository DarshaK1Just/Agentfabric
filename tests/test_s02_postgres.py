from __future__ import annotations

import os
import json

import pytest

from agentfabric.postgres_journal import PostgresJournal


@pytest.mark.skipif("AGENTFABRIC_S02_DSN" not in os.environ, reason="requires disposable S02 PostgreSQL")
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


@pytest.mark.skipif("AGENTFABRIC_S02_DSN" not in os.environ, reason="requires disposable S02 PostgreSQL")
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


@pytest.mark.skipif("AGENTFABRIC_S02_DSN" not in os.environ, reason="requires disposable S02 PostgreSQL")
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
