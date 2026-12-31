// Package settler moves debts from "asked for" to a final answer.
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

var attempts = promauto.NewCounterVec(prometheus.CounterOpts{
	Name: "settled_attempts_total", Help: "Attempts to pay, by what was learned."}, []string{"learned"})

type Sender interface {
	Send(context.Context, store.Job) (json.RawMessage, error)
}

type Settler struct {
	Store       *store.Store
	Provider    Sender
	Dedupes     bool          // true only if the provider honours the key for at least KeepsKeys
	KeepsKeys   time.Duration //
	Lease       time.Duration // how long a sender may stay quiet; safety does not depend on it
	MaxAttempts int
	slots       chan struct{}
}

// New limits this process to `parallel` payments in flight.
func New(s *store.Store, p Sender, dedupes bool, parallel int) *Settler {
	return &Settler{s, p, dedupes, 24 * time.Hour, 30 * time.Second, 12, make(chan struct{}, parallel)}
}

// Settle claims a batch, sends what is ours to send, and records what was learned: two commits however large the batch is.
// If it fails or the process dies at any point, call it again or leave it: claimed debts are picked up by Sweep.
func (s *Settler) Settle(ctx context.Context, reqs []debt.Request) error {
	if len(reqs) == 0 {
		return nil
	}
	jobs, err := s.Store.Claim(ctx, reqs, s.Lease)
	if err != nil {
		return err
	}
	return s.send(ctx, jobs)
}

func (s *Settler) send(ctx context.Context, jobs []store.Job) error {
	// Once permission is claimed, see it through: a caller who hangs up must not leave a payment in doubt. The provider client
	// has its own time limit.
	ctx = context.WithoutCancel(ctx)
	results := make([]store.Result, len(jobs))
	var wg sync.WaitGroup
	for i, job := range jobs {
		s.slots <- struct{}{}
		wg.Go(func() {
			defer func() { <-s.slots }()
			results[i] = s.attempt(ctx, job)
		})
	}
	wg.Wait()
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	return s.Store.Finish(ctx, results)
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

// Sweep takes over debts whose sender went quiet, until ctx ends. Run it in every process; they share the work.
func (s *Settler) Sweep(ctx context.Context) {
	for {
		jobs, err := s.Store.Overdue(ctx, 200, s.Lease, s.Dedupes, s.KeepsKeys, s.MaxAttempts)
		if err == nil {
			err = s.send(ctx, jobs)
		}
		if err != nil && ctx.Err() == nil {
			slog.Warn("sweep failed; will try again", "error", err)
		}
		if len(jobs) == 200 && err == nil {
			continue
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(250 * time.Millisecond):
		}
	}
}
