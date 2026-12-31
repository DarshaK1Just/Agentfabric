// Package store is the only place that decides who may send. Everything else may crash, repeat itself or run twice.
package store

import (
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"sort"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/DarshaK1Just/Agentfabric/settled/debt"
)

//go:embed schema.sql
var schema string

// States. Sending means someone was given permission; whether anything was sent is not known until a result is recorded.
const (
	Sending   = "sending"
	Settled   = "settled"
	Refused   = "refused"
	Unsure    = "unsure"
	Cancelled = "cancelled"
)

var ErrUnknown = errors.New("no such open debt")

type Store struct{ db *pgxpool.Pool }

// Job is permission to send one debt once.
type Job struct {
	Key, Namespace, Debt string
	Terms                json.RawMessage
	Attempt              int
}

type Row struct {
	Namespace string          `json:"namespace"`
	Debt      string          `json:"debt"`
	Key       string          `json:"key"`
	State     string          `json:"state"`
	Terms     json.RawMessage `json:"terms"`
	Proof     string          `json:"proof,omitempty"`
	Record    json.RawMessage `json:"record,omitempty"`
	Attempt   int             `json:"attempts"`
	Conflicts int             `json:"conflicting_requests"`
}

// Result is what one attempt learned.
type Result struct {
	Job    Job
	State  string // Settled, Refused, Unsure, or Sending for "ask again later"
	Record json.RawMessage
	Retry  time.Duration
}

func Open(ctx context.Context, dsn string, conns int32) (*Store, error) {
	cfg, err := pgxpool.ParseConfig(dsn)
	if err != nil {
		return nil, errors.New("the database address is not valid") // never echo it: it holds the password
	}
	cfg.MaxConns = conns
	db, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		return nil, err
	}
	return &Store{db}, nil
}

func (s *Store) Close()                         { s.db.Close() }
func (s *Store) Ping(ctx context.Context) error { return s.db.Ping(ctx) }

// Migrate creates the tables. Several copies may run it at once.
func (s *Store) Migrate(ctx context.Context) error {
	return pgx.BeginFunc(ctx, s.db, func(tx pgx.Tx) error {
		if _, err := tx.Exec(ctx, "SELECT pg_advisory_xact_lock(7355608)"); err != nil {
			return err
		}
		_, err := tx.Exec(ctx, schema)
		return err
	})
}

// Claim records the debts and returns a Job for each one nobody has claimed before. The unique key makes that decision, so
// two workers holding the same message can never both be told to send. Requests on other terms are recorded, never merged.
func (s *Store) Claim(ctx context.Context, reqs []debt.Request, lease time.Duration) ([]Job, error) {
	first := map[string]debt.Request{}
	var keys []string
	for _, r := range reqs {
		k := r.Key()
		if _, seen := first[k]; !seen {
			first[k] = r
			keys = append(keys, k)
		}
	}
	sort.Strings(keys) // one lock order for everyone, so overlapping batches cannot deadlock
	ns, names, terms := make([]string, len(keys)), make([]string, len(keys)), make([]string, len(keys))
	for i, k := range keys {
		ns[i], names[i], terms[i] = first[k].Namespace, first[k].Debt, string(first[k].Terms)
	}
	var jobs []Job
	err := pgx.BeginFunc(ctx, s.db, func(tx pgx.Tx) error {
		jobs = jobs[:0]
		rows, err := tx.Query(ctx, `INSERT INTO debts(key,namespace,debt,terms,state,attempt,first_sent_at,lease_until)
			SELECT k,n,d,t,'sending',1,now(),now()+$5::interval
			FROM unnest($1::text[],$2::text[],$3::text[],$4::text[]) WITH ORDINALITY u(k,n,d,t,i) ORDER BY i
			ON CONFLICT (key) DO NOTHING RETURNING key`, keys, ns, names, terms, lease)
		if err != nil {
			return err
		}
		mine, err := pgx.CollectRows(rows, pgx.RowTo[string])
		if err != nil {
			return err
		}
		for _, k := range mine {
			r := first[k]
			jobs = append(jobs, Job{k, r.Namespace, r.Debt, r.Terms, 1})
		}
		if len(mine) == len(reqs) {
			return nil
		}
		rk, rt := make([]string, len(reqs)), make([]string, len(reqs))
		for i, r := range reqs {
			rk[i], rt[i] = r.Key(), string(r.Terms)
		}
		_, err = tx.Exec(ctx, `INSERT INTO conflicts(key,terms) SELECT DISTINCT u.k,u.t FROM unnest($1::text[],$2::text[]) u(k,t)
			JOIN debts d ON d.key=u.k WHERE d.terms<>u.t ORDER BY 1,2 ON CONFLICT DO NOTHING`, rk, rt)
		return err
	})
	return jobs, err
}

// Finish records results. Proof that a debt was settled always wins; anything weaker only counts if no later attempt began.
func (s *Store) Finish(ctx context.Context, results []Result) error {
	if len(results) == 0 {
		return nil
	}
	sort.Slice(results, func(i, j int) bool { return results[i].Job.Key < results[j].Job.Key })
	n := len(results)
	keys, states, records := make([]string, n), make([]string, n), make([]*string, n)
	attempts, retry := make([]int32, n), make([]float64, n)
	for i, r := range results {
		keys[i], states[i], attempts[i], retry[i] = r.Job.Key, r.State, int32(r.Job.Attempt), r.Retry.Seconds()
		if r.Record != nil {
			text := string(r.Record)
			records[i] = &text
		}
	}
	return pgx.BeginFunc(ctx, s.db, func(tx pgx.Tx) error {
		if _, err := tx.Exec(ctx, "SELECT 1 FROM debts WHERE key=ANY($1) ORDER BY key FOR UPDATE", keys); err != nil {
			return err
		}
		_, err := tx.Exec(ctx, `UPDATE debts d SET state=u.s, record=u.r, updated_at=now(),
				proof=CASE WHEN u.s='settled' THEN 'reply' END,
				lease_until=CASE WHEN u.s='sending' THEN now()+make_interval(secs=>u.w) END
			FROM unnest($1::text[],$2::text[],$3::int[],$4::text[],$5::float8[]) u(k,s,a,r,w)
			WHERE d.key=u.k AND ((u.s='settled' AND d.state IN ('sending','unsure')) OR (d.state='sending' AND d.attempt=u.a))`,
			keys, states, attempts, records, retry)
		return err
	})
}

// Overdue takes over debts whose sender went quiet. If the provider honours the key and still remembers it, the same key may be
// sent again. Otherwise nobody can tell whether it happened, and the honest answer is "unsure".
func (s *Store) Overdue(ctx context.Context, limit int, lease time.Duration, dedupes bool, keepsKeys time.Duration, maxAttempts int) ([]Job, error) {
	rows, err := s.db.Query(ctx, `WITH late AS (
			SELECT key, ($3 AND attempt<$5 AND now()+$2::interval < first_sent_at+$4::interval) AS again FROM debts
			WHERE state='sending' AND lease_until<now() ORDER BY lease_until LIMIT $1 FOR UPDATE SKIP LOCKED),
		moved AS (UPDATE debts d SET updated_at=now(), state=CASE WHEN again THEN 'sending' ELSE 'unsure' END,
			attempt=attempt+CASE WHEN again THEN 1 ELSE 0 END, lease_until=CASE WHEN again THEN now()+$2::interval END
			FROM late WHERE d.key=late.key RETURNING d.key,namespace,debt,terms,attempt,state)
		SELECT key,namespace,debt,terms,attempt FROM moved WHERE state='sending'`, limit, lease, dedupes, keepsKeys, maxAttempts)
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, func(r pgx.CollectableRow) (j Job, err error) {
		var terms string
		err = r.Scan(&j.Key, &j.Namespace, &j.Debt, &terms, &j.Attempt)
		j.Terms = json.RawMessage(terms)
		return
	})
}

// Lookup returns what is known about each named debt; unknown names are left out.
func (s *Store) Lookup(ctx context.Context, namespace string, names []string) ([]Row, error) {
	keys := make([]string, len(names))
	for i, n := range names {
		keys[i] = debt.Key(namespace, n)
	}
	rows, err := s.db.Query(ctx, `SELECT namespace,debt,key,state,terms,coalesce(proof,''),record,attempt,
		(SELECT count(*) FROM conflicts c WHERE c.key=d.key) FROM debts d WHERE key=ANY($1)`, keys)
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, func(r pgx.CollectableRow) (o Row, err error) {
		var terms string
		var record *string
		err = r.Scan(&o.Namespace, &o.Debt, &o.Key, &o.State, &terms, &o.Proof, &record, &o.Attempt, &o.Conflicts)
		o.Terms = json.RawMessage(terms)
		if record != nil {
			o.Record = json.RawMessage(*record)
		}
		return
	})
}

// Resolve records what a person found when they looked. "It did not happen" closes the debt; paying it takes a new name.
func (s *Store) Resolve(ctx context.Context, namespace, name string, happened bool, by string) error {
	state := Cancelled
	if happened {
		state = Settled
	}
	tag, err := s.db.Exec(ctx, `UPDATE debts SET state=$2, proof='person', resolved_by=$3, lease_until=NULL, updated_at=now()
		WHERE key=$1 AND state='unsure'`, debt.Key(namespace, name), state, by)
	if err == nil && tag.RowsAffected() == 0 {
		return ErrUnknown
	}
	return err
}
