-- Which part of all debts this database holds. A debt looked for in the wrong database would seem new and be paid again.
CREATE TABLE IF NOT EXISTS cell(only_one boolean PRIMARY KEY DEFAULT true CHECK (only_one), number integer NOT NULL, of_total integer NOT NULL);
CREATE TABLE IF NOT EXISTS debts(
    key bytea PRIMARY KEY,
    namespace text NOT NULL,
    debt text NOT NULL,
    terms text NOT NULL,
    state text NOT NULL CHECK (state IN ('sending','settled','refused','unsure','cancelled')),
    attempt integer NOT NULL,
    first_sent_at timestamptz NOT NULL,
    lease_until timestamptz,
    proof text,
    record text,
    resolved_by text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((state = 'sending') = (lease_until IS NOT NULL)));
CREATE INDEX IF NOT EXISTS debts_overdue ON debts(lease_until) WHERE state = 'sending';
CREATE INDEX IF NOT EXISTS debts_unsure ON debts(key) WHERE state = 'unsure';
CREATE TABLE IF NOT EXISTS conflicts(
    key bytea NOT NULL REFERENCES debts(key),
    terms text NOT NULL,
    seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (key, terms));
