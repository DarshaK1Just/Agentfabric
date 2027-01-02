// Package store is the only place that decides who may send. Everything else may crash, repeat itself or run twice.
package store

import (
	"context"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"sort"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"go.opentelemetry.io/otel/trace"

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

var (
	ErrUnknown   = errors.New("no such open debt")
	ErrWrongCell = errors.New("wrong database")
)

// Store is one database: one cell of the system, holding a fixed share of all debts.
type Store struct {
	db            *pgxpool.Pool
	number, total int
}

// Job is permission to send one debt once.
type Job struct {
	Key, Namespace, Debt string
	Terms                json.RawMessage
	Attempt              int
	Until                time.Time         // sending later than this is not allowed
	Trace                trace.SpanContext // the trace of the request that asked; empty for a debt taken over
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
	Conflicts *int            `json:"conflicting_requests,omitempty"` // left out when answered from the cache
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
	// PostgreSQL keeps the plan it made while the table was nearly empty, which is to read all of it. Every query here finds debts
	// by an index, so that plan is never right.
	for _, plan := range []string{"enable_seqscan", "enable_hashjoin", "enable_mergejoin"} {
		cfg.ConnConfig.RuntimeParams[plan] = "off"
	}
	db, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		return nil, err
	}
	return &Store{db, 0, 1}, nil
}

func (s *Store) Close()                         { s.db.Close() }
func (s *Store) Ping(ctx context.Context) error { return s.db.Ping(ctx) }

// Migrate creates the tables. Several copies may run it at once.
func (s *Store) Migrate(ctx context.Context) error {
	return pgx.BeginFunc(ctx, s.db, func(tx pgx.Tx) error {
		if _, err := tx.Exec(ctx, "SELECT pg_advisory_xact_lock(7355608)"); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, schema); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, "INSERT INTO cell(number,of_total) VALUES ($1,$2) ON CONFLICT DO NOTHING", s.number, s.total); err != nil {
			return err
		}
		return s.check(ctx, tx)
	})
}

// check refuses a database that was set up as another cell, or for another number of cells.
func (s *Store) check(ctx context.Context, q interface {
	QueryRow(context.Context, string, ...any) pgx.Row
}) error {
	var number, total int
	if err := q.QueryRow(ctx, "SELECT number,of_total FROM cell").Scan(&number, &total); err != nil {
		return err
	}
	if number != s.number || total != s.total {
		return fmt.Errorf("%w: it is cell %d of %d, but was opened as cell %d of %d", ErrWrongCell, number, total, s.number, s.total)
	}
	return nil
}

func raw(keys []string) [][]byte {
	out := make([][]byte, len(keys))
	for i, k := range keys {
		out[i], _ = hex.DecodeString(k) // keys only ever come from debt.Key
	}
	return out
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
	until := time.Now().Round(0).Add(lease) // read before the database reads its clock, so ours ends first
	err := pgx.BeginFunc(ctx, s.db, func(tx pgx.Tx) error {
		jobs = jobs[:0]
		rows, err := tx.Query(ctx, `INSERT INTO debts(key,namespace,debt,terms,state,attempt,first_sent_at,lease_until)
			SELECT k,n,d,t,'sending',1,now(),now()+$5::interval
			FROM unnest($1::bytea[],$2::text[],$3::text[],$4::text[]) WITH ORDINALITY u(k,n,d,t,i) ORDER BY i
			ON CONFLICT (key) DO NOTHING RETURNING encode(key,'hex')`, raw(keys), ns, names, terms, lease)
		if err != nil {
			return err
		}
		mine, err := pgx.CollectRows(rows, pgx.RowTo[string])
		if err != nil {
			return err
		}
		for _, k := range mine {
			r := first[k]
			jobs = append(jobs, Job{k, r.Namespace, r.Debt, r.Terms, 1, until, r.Trace})
		}
		if len(mine) == len(reqs) {
			return nil
		}
		rk, rt := make([]string, len(reqs)), make([]string, len(reqs))
		for i, r := range reqs {
			rk[i], rt[i] = r.Key(), string(r.Terms)
		}
		_, err = tx.Exec(ctx, `INSERT INTO conflicts(key,terms) SELECT DISTINCT u.k,u.t FROM unnest($1::bytea[],$2::text[]) u(k,t)
			JOIN debts d ON d.key=u.k WHERE d.terms<>u.t ORDER BY 1,2 ON CONFLICT DO NOTHING`, raw(rk), rt)
		return err
	})
	return jobs, err
}

// Finish records results. Proof that a debt was settled always wins; anything weaker only counts if no later attempt began.
// It returns the results that counted.
func (s *Store) Finish(ctx context.Context, results []Result) ([]Result, error) {
	if len(results) == 0 {
		return nil, nil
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
	// Two writers can hold some of the same debts and block each other. That is rare and PostgreSQL then stops one of them, which
	// simply tries again; locking every row first would double the writing for everyone.
	rows, err := s.db.Query(ctx, `UPDATE debts d SET state=u.s, record=u.r, updated_at=now(),
			proof=CASE WHEN u.s='settled' THEN 'reply' END,
			lease_until=CASE WHEN u.s='sending' THEN now()+make_interval(secs=>u.w) END
		FROM unnest($1::bytea[],$2::text[],$3::int[],$4::text[],$5::float8[]) u(k,s,a,r,w)
		WHERE d.key=u.k AND ((u.s='settled' AND d.state IN ('sending','unsure')) OR (d.state='sending' AND d.attempt=u.a))
		RETURNING encode(d.key,'hex')`, raw(keys), states, attempts, records, retry)
	if err != nil {
		return nil, err
	}
	done, err := pgx.CollectRows(rows, pgx.RowTo[string])
	if err != nil {
		return nil, err
	}
	counted := make(map[string]bool, len(done))
	for _, k := range done {
		counted[k] = true
	}
	return slices.DeleteFunc(results, func(r Result) bool { return !counted[r.Job.Key] }), nil
}

// Overdue takes over debts whose sender went quiet. If the provider honours the key and still remembers it, the same key may be
// sent again. Otherwise nobody can tell whether it happened, and the honest answer is "unsure".
func (s *Store) Overdue(ctx context.Context, limit int, lease time.Duration, dedupes bool, keepsKeys time.Duration, maxAttempts int) (jobs []Job, unsure int, err error) {
	until := time.Now().Round(0).Add(lease)
	rows, err := s.db.Query(ctx, `WITH late AS (
			SELECT key, ($3 AND attempt<$5 AND now()+$2::interval < first_sent_at+$4::interval) AS again FROM debts
			WHERE state='sending' AND lease_until<now() ORDER BY lease_until LIMIT $1 FOR UPDATE SKIP LOCKED),
		moved AS (UPDATE debts d SET updated_at=now(), state=CASE WHEN again THEN 'sending' ELSE 'unsure' END,
			attempt=attempt+CASE WHEN again THEN 1 ELSE 0 END, lease_until=CASE WHEN again THEN now()+$2::interval END
			FROM late WHERE d.key=late.key RETURNING d.key,namespace,debt,terms,attempt,state)
		SELECT encode(key,'hex'),namespace,debt,terms,attempt,state FROM moved`, limit, lease, dedupes, keepsKeys, maxAttempts)
	if err != nil {
		return nil, 0, err
	}
	var j Job
	var terms, state string
	_, err = pgx.ForEachRow(rows, []any{&j.Key, &j.Namespace, &j.Debt, &terms, &j.Attempt, &state}, func() error {
		if state == Unsure {
			unsure++
			return nil
		}
		j.Terms, j.Until = json.RawMessage(terms), until
		jobs = append(jobs, j)
		return nil
	})
	if err != nil {
		return nil, 0, err
	}
	return jobs, unsure, nil
}

// Unsure counts the debts waiting for a person.
func (s *Store) Unsure(ctx context.Context) (n int64, err error) {
	err = s.db.QueryRow(ctx, "SELECT count(*) FROM debts WHERE state='unsure'").Scan(&n)
	return
}

// Lookup returns what is known about each named debt; unknown names are left out.
func (s *Store) Lookup(ctx context.Context, namespace string, names []string) ([]Row, error) {
	keys := make([]string, len(names))
	for i, n := range names {
		keys[i] = debt.Key(namespace, n)
	}
	rows, err := s.db.Query(ctx, `SELECT namespace,debt,encode(key,'hex'),state,terms,coalesce(proof,''),record,attempt,
		(SELECT count(*) FROM conflicts c WHERE c.key=d.key) FROM debts d WHERE key=ANY($1)`, raw(keys))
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
		WHERE key=$1 AND state='unsure'`, raw([]string{debt.Key(namespace, name)})[0], state, by)
	if err == nil && tag.RowsAffected() == 0 {
		return ErrUnknown
	}
	return err
}
