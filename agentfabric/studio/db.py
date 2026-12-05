"""Control-plane SQLite database (workspaces, auth, jobs, evidence, evaluations).

This is *not* the execution journal. Governed runs keep their own journal file;
rows here index and verify them.
"""

import sqlite3
from contextlib import contextmanager

from . import pgdb

MIGRATIONS = [
    # --- 1: initial schema ---
    """
    CREATE TABLE workspaces(
        id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL);
    CREATE TABLE api_keys(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        role TEXT NOT NULL CHECK(role IN ('viewer','operator','ingest')),
        secret_hash TEXT NOT NULL, label TEXT NOT NULL,
        created_at TEXT NOT NULL, revoked_at TEXT);
    CREATE TABLE audit_log(
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
        workspace_id TEXT, key_id TEXT, action TEXT NOT NULL, subject TEXT,
        outcome TEXT NOT NULL, detail_json TEXT NOT NULL DEFAULT '{}');
    CREATE TABLE connections(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        kind TEXT NOT NULL CHECK(kind IN ('native_runtime','python_sdk')),
        name TEXT NOT NULL, status TEXT NOT NULL,
        capabilities_json TEXT NOT NULL DEFAULT '[]',
        last_verified_at TEXT, last_event_at TEXT, verification_json TEXT,
        ingest_key_id TEXT, created_at TEXT NOT NULL,
        UNIQUE(workspace_id, name));
    CREATE TABLE workers(
        id TEXT PRIMARY KEY, pid INTEGER NOT NULL, started_at TEXT NOT NULL,
        heartbeat_ts REAL NOT NULL, runtime_version TEXT NOT NULL);
    CREATE TABLE jobs(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        kind TEXT NOT NULL CHECK(kind IN ('scenario_run','evaluation')),
        idempotency_key TEXT NOT NULL, request_hash TEXT NOT NULL, request_json TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('queued','running','succeeded','failed','dead')),
        attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 3,
        lease_owner TEXT, lease_epoch INTEGER NOT NULL DEFAULT 0, lease_expires_ts REAL,
        result_json TEXT, error_code TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, finished_at TEXT,
        UNIQUE(workspace_id, idempotency_key));
    CREATE INDEX jobs_claim ON jobs(status, created_at);
    CREATE TABLE runs(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        job_id TEXT REFERENCES jobs(id), evaluation_id TEXT,
        scenario_id TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('baseline','candidate')),
        revision TEXT NOT NULL, policy TEXT NOT NULL, policy_hash TEXT NOT NULL,
        fixture_version TEXT NOT NULL, runtime_identity TEXT NOT NULL,
        provenance TEXT NOT NULL CHECK(provenance IN ('native_governed','native_unprotected')),
        execution_status TEXT NOT NULL,
        safety_verdict TEXT, task_verification TEXT, regression_passed INTEGER,
        reproduces_run_id TEXT, reproduced INTEGER,
        namespace TEXT, journal_run_id TEXT, journal_path TEXT, run_dir TEXT,
        evidence_digest TEXT, created_at TEXT NOT NULL, completed_at TEXT);
    CREATE INDEX runs_ws ON runs(workspace_id, created_at);
    CREATE TABLE evidence(
        run_id TEXT PRIMARY KEY REFERENCES runs(id),
        payload_json TEXT NOT NULL, digest TEXT NOT NULL, created_at TEXT NOT NULL);
    CREATE TABLE regression_cases(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        scenario_id TEXT NOT NULL, title TEXT NOT NULL, note TEXT,
        source_run_id TEXT REFERENCES runs(id),
        in_suite INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
        UNIQUE(workspace_id, scenario_id));
    CREATE TABLE evaluations(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        job_id TEXT UNIQUE REFERENCES jobs(id),
        baseline_revision TEXT NOT NULL, candidate_revision TEXT NOT NULL,
        suite_json TEXT NOT NULL, suite_digest TEXT NOT NULL, fixture_version TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('running','complete','failed')),
        summary_json TEXT, report_digest TEXT,
        created_at TEXT NOT NULL, completed_at TEXT);
    CREATE TABLE evaluation_pairs(
        evaluation_id TEXT NOT NULL REFERENCES evaluations(id), scenario_id TEXT NOT NULL,
        baseline_run_id TEXT NOT NULL, candidate_run_id TEXT NOT NULL,
        PRIMARY KEY(evaluation_id, scenario_id));
    CREATE TABLE external_executions(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        connection_id TEXT NOT NULL REFERENCES connections(id),
        external_id TEXT NOT NULL, agent TEXT NOT NULL, revision TEXT,
        status TEXT NOT NULL, started_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        event_count INTEGER NOT NULL DEFAULT 0, head_hash TEXT NOT NULL,
        UNIQUE(connection_id, external_id));
    CREATE TABLE external_events(
        execution_id TEXT NOT NULL REFERENCES external_executions(id),
        seq INTEGER NOT NULL, event_id TEXT NOT NULL, kind TEXT NOT NULL,
        payload_json TEXT NOT NULL, payload_hash TEXT NOT NULL, redacted INTEGER NOT NULL DEFAULT 0,
        occurred_at TEXT NOT NULL, received_at TEXT NOT NULL,
        prev_hash TEXT NOT NULL, hash TEXT NOT NULL,
        PRIMARY KEY(execution_id, seq), UNIQUE(execution_id, event_id));
    """,
    # --- 2: incidents, harnesses, reproduction. The jobs table is rebuilt to allow kind 'reproduction'
    # (SQLite cannot alter a CHECK constraint); foreign keys are off only while it is swapped.
    ("""
    CREATE TABLE jobs_v2(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        kind TEXT NOT NULL CHECK(kind IN ('scenario_run','evaluation','reproduction')),
        idempotency_key TEXT NOT NULL, request_hash TEXT NOT NULL, request_json TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('queued','running','succeeded','failed','dead')),
        attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 3,
        lease_owner TEXT, lease_epoch INTEGER NOT NULL DEFAULT 0, lease_expires_ts REAL,
        result_json TEXT, error_code TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, finished_at TEXT,
        UNIQUE(workspace_id, idempotency_key));
    INSERT INTO jobs_v2(id,workspace_id,kind,idempotency_key,request_hash,request_json,status,attempts,max_attempts,
        lease_owner,lease_epoch,lease_expires_ts,result_json,error_code,created_at,updated_at,finished_at)
        SELECT id,workspace_id,kind,idempotency_key,request_hash,request_json,status,attempts,max_attempts,
        lease_owner,lease_epoch,lease_expires_ts,result_json,error_code,created_at,updated_at,finished_at FROM jobs;
    DROP TABLE jobs;
    ALTER TABLE jobs_v2 RENAME TO jobs;
    CREATE INDEX jobs_claim ON jobs(status, created_at);
    CREATE TABLE incidents(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        fingerprint TEXT NOT NULL, title TEXT NOT NULL,
        classification TEXT NOT NULL, classification_basis_json TEXT NOT NULL,
        severity TEXT NOT NULL CHECK(severity IN ('Critical','High','Medium')),
        status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','investigating','resolved','ignored')),
        owner TEXT, agent TEXT NOT NULL, tool TEXT, error_type TEXT NOT NULL, error_pattern TEXT NOT NULL,
        occurrence_count INTEGER NOT NULL, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
        representative_execution_id TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        UNIQUE(workspace_id, fingerprint));
    CREATE INDEX incidents_ws ON incidents(workspace_id, last_seen);
    CREATE TABLE incident_executions(
        incident_id TEXT NOT NULL REFERENCES incidents(id), execution_id TEXT NOT NULL,
        PRIMARY KEY(incident_id, execution_id));
    CREATE TABLE harnesses(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        name TEXT NOT NULL, version INTEGER NOT NULL, language TEXT NOT NULL CHECK(language IN ('python')),
        code TEXT NOT NULL, code_digest TEXT NOT NULL, created_at TEXT NOT NULL,
        UNIQUE(workspace_id, name, version), UNIQUE(workspace_id, code_digest));
    CREATE TABLE repro_cases(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        incident_id TEXT NOT NULL REFERENCES incidents(id), name TEXT NOT NULL,
        harness_id TEXT REFERENCES harnesses(id), fixtures_json TEXT NOT NULL, fixtures_digest TEXT NOT NULL,
        expected_json TEXT NOT NULL, source_execution_id TEXT NOT NULL, created_at TEXT NOT NULL);
    CREATE TABLE repro_runs(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        case_id TEXT NOT NULL REFERENCES repro_cases(id), job_id TEXT REFERENCES jobs(id),
        status TEXT NOT NULL CHECK(status IN ('running','complete','failed')),
        harness_digest TEXT, fixtures_digest TEXT, image TEXT, limits_json TEXT,
        payload_json TEXT, reproduced INTEGER, evidence_digest TEXT, error_code TEXT,
        created_at TEXT NOT NULL, completed_at TEXT);
    """, {"foreign_keys_off": True}),
    # --- 3: reproduction cases are immutable versions; editing fixtures or the expected condition creates a new one
    """
    ALTER TABLE repro_cases ADD COLUMN version INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE repro_cases ADD COLUMN parent_case_id TEXT REFERENCES repro_cases(id);
    ALTER TABLE repro_cases ADD COLUMN note TEXT;
    CREATE INDEX repro_cases_incident ON repro_cases(incident_id, created_at);
    """,
    # --- 4: versioned verification contracts and their evaluations (immutable once written)
    """
    CREATE TABLE contracts(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        name TEXT NOT NULL, version INTEGER NOT NULL, spec_json TEXT NOT NULL, digest TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE(workspace_id, name, version), UNIQUE(workspace_id, digest));
    CREATE TABLE contract_evaluations(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        contract_id TEXT NOT NULL REFERENCES contracts(id), contract_digest TEXT NOT NULL,
        execution_id TEXT NOT NULL REFERENCES external_executions(id), agent_revision TEXT,
        verdict TEXT NOT NULL CHECK(verdict IN ('pass','fail','inconclusive')),
        result_json TEXT NOT NULL, evidence_digest TEXT NOT NULL, created_at TEXT NOT NULL);
    CREATE INDEX contract_evals_ws ON contract_evaluations(workspace_id, contract_id, created_at);
    """,
    # --- 5: registered agent versions, regression suites, release checks (evidence is bound to a revision)
    """
    CREATE TABLE agent_versions(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        agent TEXT NOT NULL, revision TEXT NOT NULL, commit_sha TEXT, config_digest TEXT, artifact_digest TEXT,
        label TEXT, created_at TEXT NOT NULL, UNIQUE(workspace_id, agent, revision));
    CREATE TABLE suites(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        name TEXT NOT NULL, version INTEGER NOT NULL, spec_json TEXT NOT NULL, digest TEXT NOT NULL,
        created_at TEXT NOT NULL, UNIQUE(workspace_id, name, version), UNIQUE(workspace_id, digest));
    CREATE TABLE release_checks(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        suite_id TEXT NOT NULL REFERENCES suites(id), suite_digest TEXT NOT NULL,
        candidate_version_id TEXT NOT NULL REFERENCES agent_versions(id),
        baseline_version_id TEXT REFERENCES agent_versions(id),
        outcome TEXT NOT NULL CHECK(outcome IN ('pass','fail','blocked','insufficient_evidence')),
        report_json TEXT NOT NULL, report_digest TEXT NOT NULL, evidence_set_digest TEXT NOT NULL, created_at TEXT NOT NULL);
    CREATE INDEX release_checks_ws ON release_checks(workspace_id, created_at);
    """,
    # --- 6: credential lifecycle. Keys can expire (rotation grace window) and remember their connection.
    """
    ALTER TABLE api_keys ADD COLUMN expires_at TEXT;
    ALTER TABLE api_keys ADD COLUMN connection_id TEXT;
    UPDATE api_keys SET connection_id=(SELECT id FROM connections WHERE connections.ingest_key_id=api_keys.id);
    CREATE INDEX api_keys_connection ON api_keys(connection_id);
    """,
    # --- 7: runtime governance. Restricted permissions on keys, cooperative job cancellation, action policies and
    # approval-gated action requests, and audited manual reconciliation of uncertain effects.
    """
    ALTER TABLE api_keys ADD COLUMN permissions TEXT NOT NULL DEFAULT '';
    ALTER TABLE jobs ADD COLUMN cancel_requested_at TEXT;
    CREATE TABLE action_policies(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        name TEXT NOT NULL, version INTEGER NOT NULL, spec_json TEXT NOT NULL, digest TEXT NOT NULL,
        created_at TEXT NOT NULL, UNIQUE(workspace_id, name, version), UNIQUE(workspace_id, digest));
    CREATE TABLE action_requests(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        policy_id TEXT NOT NULL REFERENCES action_policies(id), policy_digest TEXT NOT NULL,
        idempotency_key TEXT NOT NULL, request_hash TEXT NOT NULL,
        tool TEXT NOT NULL, environment TEXT NOT NULL, args_digest TEXT NOT NULL, args_json TEXT NOT NULL,
        execution_ref TEXT, rule_id TEXT, destructive INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL CHECK(status IN ('allowed','denied','pending','approved','rejected','expired','consumed')),
        reason TEXT, requested_by TEXT NOT NULL, decided_by TEXT, decided_at TEXT, decision_note TEXT,
        expires_at TEXT, consumed_at TEXT, created_at TEXT NOT NULL,
        UNIQUE(workspace_id, idempotency_key));
    CREATE INDEX action_requests_ws ON action_requests(workspace_id, status, created_at);
    CREATE TABLE reconciliations(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        run_id TEXT NOT NULL REFERENCES runs(id), step_id TEXT NOT NULL, effect_key TEXT NOT NULL,
        outcome TEXT NOT NULL CHECK(outcome IN ('applied','not_applied')),
        evidence_json TEXT NOT NULL, note TEXT, independent_json TEXT NOT NULL,
        actor_key_id TEXT NOT NULL, created_at TEXT NOT NULL,
        UNIQUE(run_id, step_id, effect_key));
    """,
    # --- 8: sealed run bundles. A completed run's files are published once to the artifact store; the run row records the
    # content identity. Mutable state stays here; the bundle is immutable and addressed by its SHA-256.
    """
    ALTER TABLE runs ADD COLUMN bundle_sha256 TEXT;
    ALTER TABLE runs ADD COLUMN bundle_size INTEGER;
    ALTER TABLE runs ADD COLUMN bundle_manifest_json TEXT;
    CREATE INDEX runs_bundle ON runs(workspace_id, bundle_sha256);
    """,
    # --- 9: encrypted per-workspace secrets (AES-GCM ciphertext only; master keys live in the environment)
    """
    CREATE TABLE workspace_secrets(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id), name TEXT NOT NULL,
        kind TEXT NOT NULL, key_id TEXT NOT NULL, ciphertext TEXT NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(workspace_id, name));
    """,
    # --- 10: durable effect intents (the mediated dispatch contract): intent committed BEFORE a provider call
    """
    CREATE TABLE effect_intents(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id), op_id TEXT NOT NULL,
        job_id TEXT NOT NULL REFERENCES jobs(id), worker_id TEXT NOT NULL, lease_epoch INTEGER NOT NULL,
        tool TEXT NOT NULL, provider TEXT NOT NULL, environment TEXT NOT NULL,
        request_digest TEXT NOT NULL, idempotency_key TEXT NOT NULL, authorization_id TEXT,
        status TEXT NOT NULL CHECK(status IN ('intent','succeeded','failed','not_applied','uncertain')),
        attempts INTEGER NOT NULL DEFAULT 1, stale_completion INTEGER NOT NULL DEFAULT 0,
        receipt_json TEXT, resolution_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, completed_at TEXT,
        UNIQUE(workspace_id, op_id));
    CREATE INDEX effect_intents_status ON effect_intents(workspace_id, status);
    """,
    # --- 11: telemetry commitments v2. Events commit to their immutable metadata (time, redaction, lateness) and the
    # execution's identity; rows written before this migration stay at version 1 and are reported as legacy, never trusted.
    """
    ALTER TABLE external_events ADD COLUMN commitment_version INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE external_events ADD COLUMN late INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE external_executions ADD COLUMN commitment_version INTEGER NOT NULL DEFAULT 1;
    """,
    # --- 12: evaluations commit to their COMPLETE result (assertions, verdict, identities, provider evidence), versioned
    """
    ALTER TABLE contract_evaluations ADD COLUMN result_digest TEXT;
    ALTER TABLE contract_evaluations ADD COLUMN digest_version INTEGER NOT NULL DEFAULT 1;
    """,
    # --- 13: shared token buckets (optional, AGENTFABRIC_RATE_LIMIT_MODE=shared): one budget across every API process
    """
    CREATE TABLE rate_buckets(bucket TEXT PRIMARY KEY, tokens REAL NOT NULL, updated_ts REAL NOT NULL);
    """,
    # --- 14: authorization bound to provider and execution; attempt identity and history; immutable job deadline
    """
    ALTER TABLE action_requests ADD COLUMN provider TEXT;
    ALTER TABLE jobs ADD COLUMN deadline_ts REAL;
    ALTER TABLE effect_intents ADD COLUMN current_attempt_id TEXT;
    ALTER TABLE effect_intents ADD COLUMN review_required INTEGER NOT NULL DEFAULT 0;
    CREATE TABLE effect_attempts(
        id TEXT PRIMARY KEY, intent_id TEXT NOT NULL REFERENCES effect_intents(id), attempt_no INTEGER NOT NULL,
        job_id TEXT NOT NULL, worker_id TEXT NOT NULL, lease_epoch INTEGER NOT NULL, incarnation TEXT,
        authorization_id TEXT NOT NULL, policy_digest TEXT, rule_id TEXT, requested_by TEXT,
        status TEXT NOT NULL CHECK(status IN ('intent','succeeded','failed','uncertain')),
        receipt_json TEXT, stale_completion INTEGER NOT NULL DEFAULT 0, late_completion INTEGER NOT NULL DEFAULT 0,
        started_at TEXT NOT NULL, completed_at TEXT, UNIQUE(intent_id, attempt_no));
    """,
    # --- 15: external-runner protocol: admissions (pinned incarnation and deadline), immutable execution facts, artifact
    # intents and registrations, and a provider account identity on stored credentials
    """
    CREATE TABLE execution_admissions(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id), job_id TEXT NOT NULL REFERENCES jobs(id),
        job_attempt INTEGER NOT NULL, worker_id TEXT NOT NULL, lease_epoch INTEGER NOT NULL, incarnation TEXT NOT NULL,
        deadline_ts REAL, admitted_at TEXT NOT NULL, UNIQUE(job_id, lease_epoch));
    CREATE TABLE execution_facts(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id), job_id TEXT NOT NULL REFERENCES jobs(id),
        admission_id TEXT NOT NULL REFERENCES execution_admissions(id), incarnation TEXT NOT NULL, kind TEXT NOT NULL,
        facts_json TEXT NOT NULL, facts_digest TEXT NOT NULL, recorded_at TEXT NOT NULL, UNIQUE(admission_id, kind, facts_digest));
    CREATE TABLE artifact_intents(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id), job_id TEXT NOT NULL REFERENCES jobs(id),
        admission_id TEXT NOT NULL REFERENCES execution_admissions(id), job_attempt INTEGER NOT NULL, worker_id TEXT NOT NULL,
        lease_epoch INTEGER NOT NULL, incarnation TEXT NOT NULL, kind TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL,
        manifest_json TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('pending','registered','rejected')),
        reject_reason TEXT, created_at TEXT NOT NULL, registered_at TEXT, UNIQUE(workspace_id, job_id, admission_id, sha256));
    CREATE TABLE registered_artifacts(
        id TEXT PRIMARY KEY, intent_id TEXT NOT NULL UNIQUE REFERENCES artifact_intents(id), workspace_id TEXT NOT NULL REFERENCES workspaces(id),
        job_id TEXT NOT NULL, admission_id TEXT NOT NULL, job_attempt INTEGER NOT NULL, lease_epoch INTEGER NOT NULL, incarnation TEXT NOT NULL,
        kind TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL, manifest_json TEXT NOT NULL, registered_at TEXT NOT NULL);
    CREATE INDEX registered_artifacts_ws ON registered_artifacts(workspace_id, job_id);
    ALTER TABLE workspace_secrets ADD COLUMN account_id TEXT;
    """,
    # --- 16: provider account identity is VERIFIED against the provider when a credential is stored, not merely recorded
    """
    ALTER TABLE workspace_secrets ADD COLUMN account_verified INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE workspace_secrets ADD COLUMN account_verified_at TEXT;
    """,
    # --- 17: native telemetry is an observation, independent of external execution authority.
    """
    CREATE TABLE telemetry_traces(
        workspace_id TEXT NOT NULL REFERENCES workspaces(id), trace_id TEXT NOT NULL,
        schema_version INTEGER NOT NULL, span_count INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        PRIMARY KEY(workspace_id, trace_id));
    CREATE TABLE telemetry_spans(
        workspace_id TEXT NOT NULL, trace_id TEXT NOT NULL, span_id TEXT NOT NULL,
        record_json TEXT NOT NULL, record_hash TEXT NOT NULL, received_at TEXT NOT NULL,
        source_count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(workspace_id, trace_id, span_id),
        FOREIGN KEY(workspace_id, trace_id) REFERENCES telemetry_traces(workspace_id, trace_id));
    CREATE TABLE telemetry_span_sources(
        workspace_id TEXT NOT NULL, trace_id TEXT NOT NULL, span_id TEXT NOT NULL,
        connection_id TEXT NOT NULL REFERENCES connections(id), first_seen_at TEXT NOT NULL,
        raw_sha256 TEXT NOT NULL, source_hash TEXT NOT NULL,
        PRIMARY KEY(workspace_id, trace_id, span_id, connection_id),
        FOREIGN KEY(workspace_id, trace_id, span_id) REFERENCES telemetry_spans(workspace_id, trace_id, span_id));
    CREATE INDEX telemetry_spans_trace ON telemetry_spans(workspace_id, trace_id);
    """,
    # --- 18: ingest watermark, bounded conflict evidence, native observed incidents (17 stays as released to Codex DBs).
    """
    ALTER TABLE telemetry_traces ADD COLUMN ingest_seq INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE telemetry_spans ADD COLUMN ingest_seq INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE telemetry_spans ADD COLUMN conflict_overflow INTEGER NOT NULL DEFAULT 0;
    UPDATE telemetry_spans SET ingest_seq=(SELECT x.rn FROM (SELECT workspace_id AS w, trace_id AS t, span_id AS s, ROW_NUMBER() OVER (PARTITION BY workspace_id, trace_id ORDER BY received_at, span_id) AS rn FROM telemetry_spans) x WHERE x.w=telemetry_spans.workspace_id AND x.t=telemetry_spans.trace_id AND x.s=telemetry_spans.span_id);
    UPDATE telemetry_traces SET ingest_seq=(SELECT COUNT(*) FROM telemetry_spans s WHERE s.workspace_id=telemetry_traces.workspace_id AND s.trace_id=telemetry_traces.trace_id);
    CREATE UNIQUE INDEX telemetry_spans_seq ON telemetry_spans(workspace_id, trace_id, ingest_seq);
    CREATE TABLE telemetry_span_conflicts(
        workspace_id TEXT NOT NULL, trace_id TEXT NOT NULL, span_id TEXT NOT NULL,
        connection_id TEXT NOT NULL REFERENCES connections(id), offered_hash TEXT NOT NULL,
        stored_hash TEXT NOT NULL, first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
        delivery_count INTEGER NOT NULL DEFAULT 1, first_raw_sha256 TEXT NOT NULL,
        PRIMARY KEY(workspace_id, trace_id, span_id, connection_id, offered_hash));
    CREATE TABLE telemetry_incidents(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id), fingerprint TEXT NOT NULL,
        service_name TEXT NOT NULL, span_name TEXT NOT NULL, error_type TEXT NOT NULL, message TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open', occurrence_count INTEGER NOT NULL DEFAULT 0,
        sample_trace_id TEXT NOT NULL, sample_span_id TEXT NOT NULL,
        first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
        UNIQUE(workspace_id, fingerprint));
    CREATE TABLE telemetry_incident_spans(
        workspace_id TEXT NOT NULL, incident_id TEXT NOT NULL REFERENCES telemetry_incidents(id),
        trace_id TEXT NOT NULL, span_id TEXT NOT NULL, service_name TEXT NOT NULL, observed_at TEXT NOT NULL,
        PRIMARY KEY(workspace_id, incident_id, trace_id, span_id));
    CREATE INDEX telemetry_incidents_seen ON telemetry_incidents(workspace_id, last_seen_at);
    """,
    # --- 19: connector catalog (what is discoverable) and instances (what is connected, executed, verified).
    """
    CREATE TABLE connector_catalog(
        workspace_id TEXT NOT NULL REFERENCES workspaces(id), entry_id TEXT NOT NULL, version TEXT NOT NULL,
        mechanism TEXT NOT NULL, category TEXT NOT NULL, manifest_json TEXT NOT NULL, manifest_digest TEXT NOT NULL,
        status TEXT NOT NULL, problems_json TEXT NOT NULL, imported_at TEXT NOT NULL,
        PRIMARY KEY(workspace_id, entry_id));
    CREATE TABLE connector_instances(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id), entry_id TEXT NOT NULL,
        name TEXT NOT NULL, base_url TEXT NOT NULL, expected_account TEXT, expected_environment TEXT,
        key_id TEXT, ciphertext TEXT, credential_set_at TEXT,
        status TEXT NOT NULL DEFAULT 'configured', granted_levels TEXT NOT NULL DEFAULT '["L1"]',
        health_json TEXT, last_check_at TEXT, authenticated_at TEXT,
        first_exchange_at TEXT, exchange_count INTEGER NOT NULL DEFAULT 0, records_observed INTEGER NOT NULL DEFAULT 0,
        verified_level TEXT, verified_at TEXT, verification_json TEXT, created_at TEXT NOT NULL,
        ingest_connection_id TEXT, ingest_key_id TEXT,
        UNIQUE(workspace_id, name));
    CREATE INDEX connector_instances_ws ON connector_instances(workspace_id, status);
    """,
    # --- 20: connector authority lifecycle (grants bound to manifest, credential, endpoint and provider authority) and durable evidence.
    """
    ALTER TABLE connector_instances ADD COLUMN manifest_digest TEXT NOT NULL DEFAULT '';
    ALTER TABLE connector_instances ADD COLUMN credential_revision INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE connector_instances ADD COLUMN config_revision INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE connector_instances ADD COLUMN bound_fingerprint TEXT;
    ALTER TABLE connector_instances ADD COLUMN bound_account TEXT;
    ALTER TABLE connector_instances ADD COLUMN bound_environment TEXT;
    ALTER TABLE connector_instances ADD COLUMN observe_exchanges INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE connector_instances ADD COLUMN pull_checkpoint TEXT;
    CREATE TABLE connector_invalidations(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, connector_id TEXT NOT NULL, at TEXT NOT NULL, reason TEXT NOT NULL,
        from_revision INTEGER NOT NULL, to_revision INTEGER NOT NULL, previous_granted TEXT NOT NULL, previous_verified_level TEXT);
    CREATE INDEX connector_invalidations_cx ON connector_invalidations(workspace_id, connector_id, at);
    CREATE TABLE connector_exchanges(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, connector_id TEXT NOT NULL, kind TEXT NOT NULL,
        status TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT, config_revision INTEGER NOT NULL,
        fingerprint TEXT NOT NULL, manifest_digest TEXT NOT NULL, start_query TEXT, requests INTEGER NOT NULL DEFAULT 0,
        records_seen INTEGER NOT NULL DEFAULT 0, new_records INTEGER NOT NULL DEFAULT 0, changed_records INTEGER NOT NULL DEFAULT 0,
        duplicate_records INTEGER NOT NULL DEFAULT 0, rejected_records INTEGER NOT NULL DEFAULT 0, resumed INTEGER NOT NULL DEFAULT 0,
        error_code TEXT);
    CREATE INDEX connector_exchanges_cx ON connector_exchanges(workspace_id, connector_id, started_at);
    CREATE TABLE connector_observations(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT NOT NULL, connector_id TEXT NOT NULL, record_key TEXT NOT NULL,
        record_hash TEXT NOT NULL, record_json TEXT NOT NULL, exchange_id TEXT NOT NULL, observed_at TEXT NOT NULL,
        UNIQUE(workspace_id, connector_id, record_key, record_hash));
    CREATE INDEX connector_observations_cx ON connector_observations(workspace_id, connector_id, seq);
    """,
    # --- 21: evidence relationship model (renumbered from 20 when M3 took 20; never applied outside tests), projected incrementally from native observations (off the ingest path).
    """
    CREATE TABLE intel_checkpoint(
        workspace_id TEXT NOT NULL, trace_id TEXT NOT NULL, projected_seq INTEGER NOT NULL,
        PRIMARY KEY(workspace_id, trace_id));
    CREATE TABLE intel_entities(
        workspace_id TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, spans INTEGER NOT NULL DEFAULT 0,
        errors INTEGER NOT NULL DEFAULT 0, duration_ns_total BIGINT NOT NULL DEFAULT 0,
        input_tokens BIGINT NOT NULL DEFAULT 0, output_tokens BIGINT NOT NULL DEFAULT 0,
        first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, PRIMARY KEY(workspace_id, kind, name));
    CREATE TABLE intel_edges(
        workspace_id TEXT NOT NULL, src TEXT NOT NULL, dst TEXT NOT NULL, calls INTEGER NOT NULL DEFAULT 0,
        errors INTEGER NOT NULL DEFAULT 0, duration_ns_total BIGINT NOT NULL DEFAULT 0,
        first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, sample_trace_id TEXT NOT NULL, PRIMARY KEY(workspace_id, src, dst));
    CREATE TABLE intel_service_versions(
        workspace_id TEXT NOT NULL, service TEXT NOT NULL, version TEXT NOT NULL, spans INTEGER NOT NULL DEFAULT 0,
        errors INTEGER NOT NULL DEFAULT 0, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
        first_seen_ns BIGINT NOT NULL, last_seen_ns BIGINT NOT NULL DEFAULT 0, PRIMARY KEY(workspace_id, service, version));
    CREATE TABLE intel_version_traces(
        workspace_id TEXT NOT NULL, service TEXT NOT NULL, version TEXT NOT NULL, trace_id TEXT NOT NULL, stratum TEXT NOT NULL,
        failed INTEGER NOT NULL, first_seen_ns BIGINT NOT NULL, PRIMARY KEY(workspace_id, service, version, trace_id));
    CREATE INDEX intel_version_traces_sv ON intel_version_traces(workspace_id, service, version);
    CREATE TABLE intel_pending(
        workspace_id TEXT NOT NULL, trace_id TEXT NOT NULL, child_span_id TEXT NOT NULL, parent_span_id TEXT NOT NULL,
        child_service TEXT NOT NULL, child_error INTEGER NOT NULL, child_duration_ns BIGINT NOT NULL,
        PRIMARY KEY(workspace_id, trace_id, child_span_id));
    CREATE INDEX intel_pending_parent ON intel_pending(workspace_id, trace_id, parent_span_id);
    """,
    # --- 22: explicit, authorized verification bindings and immutable verification evidence.
    """
    CREATE TABLE verification_bindings(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id), name TEXT NOT NULL, connector_id TEXT NOT NULL,
        connector_name TEXT NOT NULL, object TEXT NOT NULL, id_attribute TEXT NOT NULL, field TEXT NOT NULL, expected TEXT NOT NULL,
        failure_values TEXT NOT NULL, unknown_values TEXT NOT NULL, connector_fingerprint TEXT NOT NULL, connector_config_revision INTEGER NOT NULL,
        created_by TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(workspace_id, name));
    CREATE TABLE verification_evidence(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id), trace_id TEXT NOT NULL, trace_watermark INTEGER NOT NULL,
        binding_id TEXT NOT NULL, connector_id TEXT NOT NULL, connector_fingerprint TEXT NOT NULL, connector_config_revision INTEGER NOT NULL,
        provider_account TEXT, provider_environment TEXT, object TEXT NOT NULL, identifier TEXT NOT NULL, status TEXT NOT NULL,
        state_value TEXT, classification TEXT, reason TEXT, observed_at TEXT NOT NULL, plan_id TEXT, step_id TEXT, evidence_hash TEXT NOT NULL);
    CREATE INDEX verification_evidence_trace ON verification_evidence(workspace_id, trace_id, observed_at);
    """,
    # --- 23: evidence-gap verification plans and their approval-gated, read-only steps.
    """
    CREATE TABLE verification_plans(
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id), trace_id TEXT NOT NULL, trace_watermark INTEGER NOT NULL,
        status TEXT NOT NULL, gaps_json TEXT NOT NULL, abstention_json TEXT, plan_digest TEXT NOT NULL, created_by TEXT NOT NULL,
        created_at TEXT NOT NULL, expires_at TEXT NOT NULL);
    CREATE INDEX verification_plans_trace ON verification_plans(workspace_id, trace_id, created_at);
    CREATE TABLE verification_steps(
        id TEXT PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES verification_plans(id), workspace_id TEXT NOT NULL, seq INTEGER NOT NULL,
        action TEXT NOT NULL, binding_id TEXT, connector_id TEXT, connector_fingerprint TEXT, provider TEXT, object TEXT, identifier TEXT,
        identifier_key TEXT, resolves TEXT NOT NULL, cost_requests INTEGER NOT NULL DEFAULT 0, authorization_state TEXT NOT NULL DEFAULT 'not_requested',
        approved_by TEXT, approved_at TEXT, approval_expires_at TEXT, status TEXT NOT NULL DEFAULT 'proposed', result_json TEXT,
        evidence_id TEXT, executed_at TEXT, started_at TEXT, UNIQUE(plan_id, seq));
    """,
    # --- 24: durable, append-only native export activity. Connection views derive
    # last_event_at from it, avoiding a shared connection-row write per export.
    """
    CREATE TABLE telemetry_connection_activity(
        connection_id TEXT NOT NULL REFERENCES connections(id),
        observed_at TEXT NOT NULL, receipt_id TEXT NOT NULL,
        PRIMARY KEY(connection_id, observed_at, receipt_id));
    """,
]


class _SqliteConnection(sqlite3.Connection):
    """sqlite3 connection that can carry the run-file store (``conn.files``), like PgConnection does."""
    files = None


def attach_files(conn, settings):
    """Give a connection access to this deployment's sealed run files (artifact store + working-copy cache)."""
    from .artifacts import RunFiles
    conn.files = _run_files(settings)
    return conn


def _run_files(settings, _cache={}):
    from .artifacts import RunFiles
    key = (str(settings.data_dir), settings.artifact_store)
    if key not in _cache:
        _cache[key] = RunFiles(settings)
    return _cache[key]


def connect(target, *, readonly=False, settings=None):
    """Open the control-plane database: a PostgreSQL URL (``postgresql://...``) or a SQLite file path."""
    if pgdb.is_url(target):
        conn = pgdb.connect(target)
        return attach_files(conn, settings) if settings is not None else conn
    # One connection per request or worker, used sequentially; FastAPI may hop threads.
    conn = sqlite3.connect(str(target), timeout=10.0, isolation_level=None, check_same_thread=False,
                           factory=_SqliteConnection)
    if settings is not None:
        attach_files(conn, settings)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    if not readonly:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
    return conn


def is_postgres(conn):
    return getattr(conn, "dialect", "sqlite") == "postgres"


def schema_version(conn):
    """Applied migration count. SQLite keeps it in ``user_version``; PostgreSQL in a one-row table."""
    if not is_postgres(conn):
        return conn.execute("PRAGMA user_version").fetchone()[0]
    if conn.execute("SELECT to_regclass('schema_version')").fetchone()[0] is None:
        return 0
    row = conn.execute("SELECT version FROM schema_version WHERE id=1").fetchone()
    return row[0] if row else 0


def set_schema_version(conn, version):
    if is_postgres(conn):
        conn.execute("INSERT INTO schema_version(id,version) VALUES (1,?) "
                     "ON CONFLICT(id) DO UPDATE SET version=excluded.version", (version,))
    else:
        conn.execute(f"PRAGMA user_version={version}")


def _postgres_sql(index, sql):
    """PostgreSQL form of a migration. SQLite rebuilds ``jobs`` to widen a CHECK; PostgreSQL alters the constraint."""
    if index == 1:
        start = sql.index("CREATE TABLE jobs_v2(")
        marker = "CREATE INDEX jobs_claim ON jobs(status, created_at);"
        end = sql.index(marker) + len(marker)
        sql = (sql[:start]
               + "ALTER TABLE jobs DROP CONSTRAINT jobs_kind_check;\n"
               + "ALTER TABLE jobs ADD CONSTRAINT jobs_kind_check CHECK(kind IN ('scenario_run','evaluation','reproduction'));"
               + sql[end:])
    return pgdb.translate_ddl(sql)


def migrate(conn):
    postgres = is_postgres(conn)
    if postgres:  # under the write lock: concurrent CREATE ... IF NOT EXISTS can still collide in the catalog
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS schema_version("
                         "id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL)")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    if schema_version(conn) > len(MIGRATIONS):
        raise RuntimeError("Control-plane database is newer than this build")
    for index in range(len(MIGRATIONS)):
        if schema_version(conn) > index:
            continue
        entry = MIGRATIONS[index]
        sql, options = (entry, {}) if isinstance(entry, str) else entry
        fk_off = options.get("foreign_keys_off", False) and not postgres
        if fk_off:
            conn.execute("PRAGMA foreign_keys=OFF")  # cannot be changed inside a transaction
        conn.execute("BEGIN IMMEDIATE")
        try:
            if schema_version(conn) > index:  # another process migrated while we waited for the write lock
                conn.execute("COMMIT")
                continue
            for statement in (_postgres_sql(index, sql) if postgres else sql).split(";\n"):
                if statement.strip():
                    conn.execute(statement)
            if fk_off:
                violations = conn.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise RuntimeError(f"migration {index + 1} would break {len(violations)} foreign key(s)")
            set_schema_version(conn, index + 1)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            if fk_off:
                conn.execute("PRAGMA foreign_keys=ON")
    return len(MIGRATIONS)


def epoch_sql(conn):
    """SQL expression for the database's own clock (seconds since the epoch). Lease expiry is judged by this, never by
    a worker's clock, so skewed worker or API hosts cannot extend or shorten a lease."""
    if is_postgres(conn):
        return "EXTRACT(EPOCH FROM clock_timestamp())::double precision"
    return "((julianday('now') - 2440587.5) * 86400.0)"


_PROCESS_LOCKS, _PROCESS_LOCKS_GUARD = {}, __import__("threading").Lock()


def hold_lock(conn, key):
    """Hold a named lock until ``release_locks(conn)``: a PostgreSQL session advisory lock (across processes) or, on SQLite, a
    process lock. Used to make a quota check and the insert it guards one atomic step per workspace and resource."""
    if is_postgres(conn):
        conn.execute("SELECT pg_advisory_lock(hashtext(?))", (key,))
    else:
        with _PROCESS_LOCKS_GUARD:
            lock = _PROCESS_LOCKS.setdefault(key, __import__("threading").RLock())
        lock.acquire()
        conn.held = list(getattr(conn, "held", None) or []) + [lock]
    return conn


def release_locks(conn):
    if is_postgres(conn):
        conn.execute("SELECT pg_advisory_unlock_all()")
    else:
        for lock in reversed(getattr(conn, "held", None) or []):
            lock.release()
        conn.held = []


def for_update(conn):
    """Row lock suffix. SQLite has none (its write transaction is exclusive); PostgreSQL locks the selected row."""
    return " FOR UPDATE" if is_postgres(conn) else ""


@contextmanager
def tx(conn, *, row=False, key=None, observation=False):
    """Write transaction.

    Default: serialised against every other write transaction (SQLite ``BEGIN IMMEDIATE``; PostgreSQL one advisory lock).
    ``observation=True``: PostgreSQL takes a shared global barrier; observation writers must also lock their own
    trace and incident keys before touching shared observation rows. An exclusive default writer waits for them.
    ``row=True``: PostgreSQL uses a plain READ COMMITTED transaction and the caller must rely on row locks or conditional
    updates. ``key``: PostgreSQL serialises only transactions that share the key (e.g. one workspace's admission quota).
    SQLite is always fully serialised, which is stricter and therefore still correct."""
    if observation and (row or key):
        raise ValueError("observation transactions cannot combine with row or key mode")
    try:
        if observation and is_postgres(conn):
            conn.begin_observation()
        elif is_postgres(conn) and (row or key):
            conn.execute("BEGIN")
            if key:
                conn.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (key,))
        else:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def open_db(settings):
    settings.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    settings.runs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn = connect(settings.control_db, settings=settings)
    migrate(conn)
    return conn
