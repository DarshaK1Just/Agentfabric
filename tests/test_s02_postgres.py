from __future__ import annotations

import os
import json

import pytest

from agentfabric.postgres_journal import PostgresJournal


@pytest.mark.skipif("AGENTFABRIC_S02_DSN" not in os.environ, reason="requires disposable S02 PostgreSQL")
def test_postgres_journal_appends_event_and_checkpoint_atomically() -> None:
    journal = PostgresJournal(os.environ["AGENTFABRIC_S02_DSN"])
    journal.reset_for_test()
    journal.append("workflow", 1, '{"type":"workflow_started"}', '{"logical_time":1}')
    assert tuple(json.loads(item) for item in journal.events("workflow")) == (
        {"type": "workflow_started"},
    )
    assert json.loads(journal.checkpoint("workflow") or "null") == {"logical_time": 1}
