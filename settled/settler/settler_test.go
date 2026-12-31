package settler

import (
	"context"
	"encoding/json"
	"fmt"
	"math/rand/v2"
	"net/http/httptest"
	"slices"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/DarshaK1Just/Agentfabric/settled/debt"
	"github.com/DarshaK1Just/Agentfabric/settled/provider"
	"github.com/DarshaK1Just/Agentfabric/settled/store"
	"github.com/DarshaK1Just/Agentfabric/settled/storetest"
)

var ctx = context.Background()

func requests(ns string, n int) []debt.Request {
	out := make([]debt.Request, n)
	for i := range out {
		out[i] = debt.Request{Namespace: ns, Debt: fmt.Sprint("d", i), Terms: json.RawMessage(`{"amount":5}`)}
	}
	return out
}

func states(t *testing.T, s *store.Store, reqs []debt.Request) map[string]store.Row {
	var names []string
	for _, r := range reqs {
		names = append(names, r.Debt)
	}
	rows, err := s.Lookup(ctx, reqs[0].Namespace, names)
	if err != nil {
		t.Fatal(err)
	}
	out := map[string]store.Row{}
	for _, r := range rows {
		out[r.Debt] = r
	}
	return out
}

func unique(t *testing.T) string { return fmt.Sprintf("%s-%d", t.Name(), time.Now().UnixNano()) }

// Eight workers get overlapping, shuffled copies of the same debts while the provider loses and drops replies.
func TestManyWorkersPayOnce(t *testing.T) {
	for _, honours := range []bool{true, false} {
		t.Run(fmt.Sprint("honours keys=", honours), func(t *testing.T) {
			t.Parallel()
			fake := &provider.Fake{HonoursKeys: honours, Latency: time.Millisecond, LoseReply: 0.1, FailBefore: 0.1}
			srv := httptest.NewServer(fake.Handler())
			defer srv.Close()
			reqs := requests(unique(t), 400)
			run, stop := context.WithCancel(ctx)
			var workers, sweeps sync.WaitGroup
			var main *store.Store
			for range 8 {
				s := storetest.Open(t)
				main = s
				st := New(s, provider.New(srv.URL, time.Second, 64), honours, 64)
				workers.Go(func() {
					mine := append([]debt.Request(nil), reqs...)
					rand.Shuffle(len(mine), func(i, j int) { mine[i], mine[j] = mine[j], mine[i] })
					for len(mine) > 0 {
						n := min(len(mine), 60)
						if err := st.Settle(ctx, mine[:n]); err != nil {
							t.Error(err)
						}
						mine = mine[n:]
					}
				})
				sweeps.Go(func() { st.Sweep(run) })
			}
			workers.Wait()
			var got map[string]store.Row
			for end := time.Now().Add(30 * time.Second); time.Now().Before(end); time.Sleep(100 * time.Millisecond) {
				open := 0
				got = states(t, main, reqs)
				for _, r := range got {
					if r.State == store.Sending {
						open++
					}
				}
				if open == 0 {
					break
				}
			}
			stop()
			sweeps.Wait()
			count := map[string]int{}
			for _, r := range reqs {
				row, paid := got[r.Debt], fake.Paid(r.Namespace, r.Debt).Times
				count[row.State]++
				if paid > 1 {
					t.Errorf("%s was paid %d times", r.Debt, paid)
				}
				if row.State == store.Settled && paid != 1 || row.State != store.Settled && row.State != store.Unsure {
					t.Errorf("%s is %q but was paid %d times", r.Debt, row.State, paid)
				}
			}
			if honours && count[store.Settled] != 400 || !honours && (count[store.Unsure] == 0 || count[store.Settled] < 200) {
				t.Errorf("states: %v", count)
			}
		})
	}
}

type script func(int) (json.RawMessage, error)

type scripted struct {
	calls atomic.Int32
	do    script
}

func (s *scripted) Send(context.Context, store.Job) (json.RawMessage, error) {
	return s.do(int(s.calls.Add(1)))
}

func paid(int) (json.RawMessage, error) { return json.RawMessage(`{"id":1}`), nil }
func lost(int) (json.RawMessage, error) { return nil, provider.ErrLost }

func sweepUntil(t *testing.T, st *Settler, reqs []debt.Request, want string) store.Row {
	t.Helper()
	run, stop := context.WithTimeout(ctx, 15*time.Second)
	defer stop()
	go st.Sweep(run)
	for run.Err() == nil {
		if row := states(t, st.Store, reqs)["d0"]; row.State == want {
			return row
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatalf("never became %s: %+v", want, states(t, st.Store, reqs))
	return store.Row{}
}

// A worker is told to send and dies. Nobody knows whether it sent.
func TestDiesAfterClaim(t *testing.T) {
	for honours, want := range map[bool]string{true: store.Settled, false: store.Unsure} {
		t.Run(fmt.Sprint("honours keys=", honours), func(t *testing.T) {
			s, reqs, p := storetest.Open(t), requests(unique(t), 1), &scripted{do: paid}
			if jobs, err := s.Claim(ctx, reqs, 50*time.Millisecond); err != nil || len(jobs) != 1 {
				t.Fatal(jobs, err)
			}
			st := New(s, p, honours, 4)
			if err := st.Settle(ctx, reqs); err != nil || p.calls.Load() != 0 {
				t.Fatalf("a repeat sent again: %d %v", p.calls.Load(), err)
			}
			sweepUntil(t, st, reqs, want)
			if n := p.calls.Load(); honours && n != 1 || !honours && n != 0 {
				t.Errorf("honours=%v: sent %d times", honours, n)
			}
		})
	}
}

func TestForgottenKeyIsNotReused(t *testing.T) {
	s, reqs, p := storetest.Open(t), requests(unique(t), 1), &scripted{do: lost}
	st := New(s, p, true, 4)
	st.KeepsKeys = st.Lease // so a second attempt could outlive the provider's memory
	if err := st.Settle(ctx, reqs); err != nil {
		t.Fatal(err)
	}
	sweepUntil(t, st, reqs, store.Unsure)
	if p.calls.Load() != 1 {
		t.Errorf("sent %d times", p.calls.Load())
	}
}

func TestRefusals(t *testing.T) {
	s := storetest.Open(t)
	first := requests(unique(t), 1)
	New(s, &scripted{do: func(int) (json.RawMessage, error) { return nil, provider.ErrRefused }}, true, 4).Settle(ctx, first)
	if got := states(t, s, first)["d0"].State; got != store.Refused {
		t.Errorf("a clear refusal became %s", got)
	}
	later := requests(unique(t)+"b", 1)
	st := New(s, &scripted{do: func(n int) (json.RawMessage, error) {
		if n == 1 {
			return nil, provider.ErrLost
		}
		return nil, provider.ErrRefused
	}}, true, 4)
	st.Settle(ctx, later)
	sweepUntil(t, st, later, store.Unsure) // the first attempt may have paid, so "refused" would be a guess
}

func TestLateProofWinsAndStaleNewsDoesNot(t *testing.T) {
	s, reqs := storetest.Open(t), requests(unique(t), 1)
	jobs, err := s.Claim(ctx, reqs, time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	put := func(state string, attempt int) string {
		j := jobs[0]
		j.Attempt = attempt
		r := store.Result{Job: j, State: state}
		if state == store.Settled {
			r.Record = json.RawMessage(`{"id":1}`)
		}
		counted, err := s.Finish(ctx, []store.Result{r})
		if err != nil {
			t.Fatal(err)
		}
		if after := states(t, s, reqs)["d0"].State; len(counted) == 1 && after != state {
			t.Errorf("%s was reported as recorded, but the debt is %s", state, after)
		}
		return states(t, s, reqs)["d0"].State
	}
	for _, step := range []struct {
		state   string
		attempt int
		want    string
	}{{store.Refused, 9, store.Sending}, {store.Unsure, 1, store.Unsure}, {store.Refused, 1, store.Unsure},
		{store.Settled, 1, store.Settled}, {store.Unsure, 1, store.Settled}, {store.Sending, 1, store.Settled}} {
		if got := put(step.state, step.attempt); got != step.want {
			t.Fatalf("after %s (attempt %d): %s, want %s", step.state, step.attempt, got, step.want)
		}
	}
}

func TestOtherTermsAreRecordedNotPaid(t *testing.T) {
	s, reqs, p := storetest.Open(t), requests(unique(t), 1), &scripted{do: paid}
	other := reqs[0]
	other.Terms = json.RawMessage(`{"amount":9}`)
	st := New(s, p, true, 4)
	for _, batch := range [][]debt.Request{{reqs[0], other}, {other}, {other, reqs[0]}} {
		if err := st.Settle(ctx, batch); err != nil {
			t.Fatal(err)
		}
	}
	row := states(t, s, reqs)["d0"]
	if p.calls.Load() != 1 || string(row.Terms) != `{"amount":5}` || *row.Conflicts != 1 {
		t.Errorf("sent %d, %+v", p.calls.Load(), row)
	}
}

type patient struct{ started chan struct{} }

func (p patient) Send(ctx context.Context, _ store.Job) (json.RawMessage, error) {
	close(p.started)
	select {
	case <-ctx.Done():
		return nil, provider.ErrLost
	case <-time.After(300 * time.Millisecond):
		return json.RawMessage(`{"id":1}`), nil
	}
}

// Hanging up, or stopping a worker politely, must not turn a payment in progress into a mystery.
func TestHangingUpDoesNotInterruptAPayment(t *testing.T) {
	s, reqs, p := storetest.Open(t), requests(unique(t), 1), patient{make(chan struct{})}
	caller, hangUp := context.WithCancel(ctx)
	go func() { <-p.started; hangUp() }()
	if err := New(s, p, false, 4).Settle(caller, reqs); err != nil {
		t.Fatal(err)
	}
	if got := states(t, s, reqs)["d0"].State; got != store.Settled {
		t.Errorf("the debt is %s", got)
	}
}

// A worker that was frozen past its lease must not send: someone may have written the debt off meanwhile.
func TestTooLateToSend(t *testing.T) {
	s, reqs, p := storetest.Open(t), requests(unique(t), 1), &scripted{do: paid}
	st := New(s, p, false, 1)
	st.Lease = -time.Second
	if err := st.Settle(ctx, reqs); err != nil {
		t.Fatal(err)
	}
	st.Close()
	if p.calls.Load() != 0 {
		t.Error("it was sent after the lease had ended")
	}
}

type slowFirst struct{ calls atomic.Int32 }

func (s *slowFirst) Send(context.Context, store.Job) (json.RawMessage, error) {
	if s.calls.Add(1) == 1 {
		time.Sleep(1500 * time.Millisecond)
	}
	return json.RawMessage(`{}`), nil
}

// The flaw that limited the first version to 660 debts a second: one slow payment held up everything behind it.
func TestSlowPaymentHoldsUpNobody(t *testing.T) {
	s, reqs := storetest.Open(t), requests(unique(t), 300)
	st := New(s, &slowFirst{}, true, 8)
	defer st.Close()
	begin := time.Now()
	for part := range slices.Chunk(reqs, 50) {
		if err := st.Take(ctx, part); err != nil {
			t.Fatal(err)
		}
	}
	for time.Since(begin) < 1200*time.Millisecond {
		n := 0
		for _, r := range states(t, s, reqs) {
			if r.State == store.Settled {
				n++
			}
		}
		if n == 299 {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Error("the others were still waiting for the slow payment")
}
