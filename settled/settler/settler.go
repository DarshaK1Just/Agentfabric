// Package settler moves debts from "asked for" to a final answer.
//
// Claiming, sending and recording run side by side, so a slow payment holds up nothing but itself. An earlier version finished
// one batch before starting the next; every batch then waited for its slowest payment, and a worker sat 94% idle.
package settler

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"math/rand/v2"
	"sync"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promauto"

	"github.com/DarshaK1Just/Agentfabric/settled/debt"
	"github.com/DarshaK1Just/Agentfabric/settled/provider"
	"github.com/DarshaK1Just/Agentfabric/settled/store"
)

var (
	attempts = promauto.NewCounterVec(prometheus.CounterOpts{
		Name: "settled_attempts_total", Help: "Attempts to pay, by what was learned."}, []string{"learned"})
	recorded = promauto.NewHistogram(prometheus.HistogramOpts{
		Name: "settled_record_batch_size", Help: "Results recorded in one commit.", Buckets: prometheus.ExponentialBuckets(1, 4, 7)})
)

type Sender interface {
	Send(context.Context, store.Job) (json.RawMessage, error)
}

type Settler struct {
	Store       *store.Store
	Provider    Sender
	Dedupes     bool          // true only if the provider honours the key for at least KeepsKeys
	KeepsKeys   time.Duration //
	Lease       time.Duration // how long permission to send lasts
	MaxAttempts int
	Learned     func([]store.Result) // told about results that were recorded, once that is safe; may be nil

	jobs    chan work
	results chan learned
	senders sync.WaitGroup
	writers sync.WaitGroup
}

type work struct {
	job  store.Job
	done func()
}

type learned struct {
	result store.Result
	done   func()
}

const (
	writers  = 4    // commits in progress at once
	maxWrite = 1000 // results in one commit
)

// New starts a settler with at most `parallel` payments in flight. Call Close when nothing will be added any more.
func New(s *store.Store, p Sender, dedupes bool, parallel int) *Settler {
	st := &Settler{Store: s, Provider: p, Dedupes: dedupes, KeepsKeys: 24 * time.Hour, Lease: 30 * time.Second, MaxAttempts: 12,
		jobs: make(chan work, parallel), results: make(chan learned, writers*maxWrite)}
	for range parallel {
		st.senders.Go(st.sendAll)
	}
	for range writers {
		st.writers.Go(st.recordAll)
	}
	return st
}

// Close finishes and records everything already claimed.
func (s *Settler) Close() {
	close(s.jobs)
	s.senders.Wait()
	close(s.results)
	s.writers.Wait()
}

// Take claims requests and queues what is ours to send. When it returns nil the requests are safe in the database, so whoever
// brought them may forget them: if this process dies, another one's Sweep finds the claims. It waits while the queue is full.
func (s *Settler) Take(ctx context.Context, reqs []debt.Request) error {
	return s.take(ctx, reqs, func() {})
}

// Settle is Take, and then waits until every debt it claimed has an answer.
func (s *Settler) Settle(ctx context.Context, reqs []debt.Request) error {
	var wg sync.WaitGroup
	err := s.take(ctx, reqs, wg.Done, &wg)
	wg.Wait()
	return err
}

func (s *Settler) take(ctx context.Context, reqs []debt.Request, done func(), wait ...*sync.WaitGroup) error {
	if len(reqs) == 0 {
		return nil
	}
	jobs, err := s.Store.Claim(ctx, reqs, s.Lease)
	if err != nil {
		return err
	}
	for _, wg := range wait {
		wg.Add(len(jobs))
	}
	for _, j := range jobs {
		s.jobs <- work{j, done}
	}
	return nil
}

func (s *Settler) sendAll() {
	for w := range s.jobs {
		// Permission runs out. After that another worker may have taken over, or a person may have written the debt off, so
		// sending now could pay something already dealt with. Whoever holds it next decides.
		if time.Now().Round(0).After(w.job.Until) {
			attempts.WithLabelValues("too late to send").Inc()
			w.done()
			continue
		}
		// Not the caller's context: once we send, we see it through. The provider client has its own time limit.
		s.results <- learned{s.attempt(context.Background(), w.job), w.done}
	}
}

func (s *Settler) attempt(ctx context.Context, job store.Job) store.Result {
	record, err := s.Provider.Send(ctx, job)
	r := store.Result{Job: job, Record: record, State: store.Settled}
	switch {
	case err == nil:
	case errors.Is(err, provider.ErrRefused) && job.Attempt == 1:
		r.State = store.Refused
	case s.Dedupes && !errors.Is(err, provider.ErrRefused):
		r.State = store.Sending // the same key may be sent again; wait longer each time
		r.Retry = time.Duration((0.5 + rand.Float64()) * float64(min(200*time.Millisecond<<min(job.Attempt-1, 8), 20*time.Second)))
	default: // no reply and no keys, or refused after an earlier attempt that may have paid
		r.State = store.Unsure
	}
	if err != nil {
		r.Record = nil
	}
	attempts.WithLabelValues(r.State).Inc()
	return r
}

// recordAll writes whatever has arrived in one commit. Under light load that is one result at once; under heavy load a commit
// takes long enough for hundreds to gather, so the batch grows by itself.
func (s *Settler) recordAll() {
	for first := range s.results {
		batch := []learned{first}
	gather:
		for len(batch) < maxWrite {
			select {
			case l, open := <-s.results:
				if !open {
					break gather
				}
				batch = append(batch, l)
			default:
				break gather
			}
		}
		results := make([]store.Result, len(batch))
		for i, l := range batch {
			results[i] = l.result
		}
		recorded.Observe(float64(len(batch)))
		results, err := s.record(results)
		if err != nil { // the claims stay open, so a sweep will ask again or say "unsure"
			slog.Error("could not record results", "count", len(batch), "error", err)
		} else if s.Learned != nil {
			s.Learned(results)
		}
		for _, l := range batch {
			l.done()
		}
	}
}

func (s *Settler) record(results []store.Result) (kept []store.Result, err error) {
	for wait := 50 * time.Millisecond; wait < 7*time.Second; wait *= 2 {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		kept, err = s.Store.Finish(ctx, results)
		cancel()
		if err == nil {
			return kept, nil
		}
		time.Sleep(wait)
	}
	return nil, err
}

// Sweep takes over debts whose sender went quiet, until ctx ends. Run it in every process; they share the work.
func (s *Settler) Sweep(ctx context.Context) {
	for {
		jobs, err := s.Store.Overdue(ctx, 500, s.Lease, s.Dedupes, s.KeepsKeys, s.MaxAttempts)
		if err != nil && ctx.Err() == nil {
			slog.Warn("sweep failed; will try again", "error", err)
		}
		for _, j := range jobs {
			s.jobs <- work{j, func() {}}
		}
		if len(jobs) == 500 {
			continue
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(250 * time.Millisecond):
		}
	}
}
