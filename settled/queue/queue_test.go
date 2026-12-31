package queue

import (
	"context"
	"errors"
	"fmt"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/twmb/franz-go/pkg/kgo"

	"github.com/DarshaK1Just/Agentfabric/settled/debt"
	"github.com/DarshaK1Just/Agentfabric/settled/store"
)

// A batch that fails is handed over again, by this worker or the next, and unreadable messages are kept, not dropped.
func TestNothingIsLost(t *testing.T) {
	addr := os.Getenv("SETTLED_TEST_KAFKA")
	if addr == "" {
		if os.Getenv("SETTLED_REQUIRE_FULL") != "" {
			t.Fatal("SETTLED_TEST_KAFKA is required")
		}
		t.Skip("set SETTLED_TEST_KAFKA to a throwaway broker")
	}
	brokers := strings.Split(addr, ",")
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	for range 2 { // creating twice is fine
		if err := Create(ctx, brokers, 2, 4, 1); err != nil {
			t.Fatal(err)
		}
	}
	p, err := NewProducer(brokers, 1)
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close()
	ns := fmt.Sprint("q", time.Now().UnixNano())
	if err := p.cl.ProduceSync(ctx, &kgo.Record{Topic: Topic(0), Key: []byte(ns), Value: []byte("not json " + ns)}).FirstErr(); err != nil {
		t.Fatal(err)
	}
	var reqs []debt.Request
	for i := range 50 {
		reqs = append(reqs, debt.Request{Namespace: ns, Debt: fmt.Sprint(i), Terms: []byte(`{}`)})
	}
	if err := errors.Join(p.Publish(ctx, reqs)...); err != nil {
		t.Fatal(err)
	}
	seen := map[string]int{}
	note := func(reqs []debt.Request) (all bool) {
		for _, r := range reqs {
			if r.Namespace == ns {
				seen[r.Debt]++
			}
		}
		return len(seen) == 50
	}
	// The first worker sees everything, never succeeds, and is stopped.
	first, stop := context.WithCancel(ctx)
	Consume(first, brokers, 0, 1, 100, func(_ context.Context, reqs []debt.Request) error {
		note(reqs)
		stop()
		return errors.New("database is down")
	})
	if len(seen) == 0 {
		t.Fatal("the first worker saw nothing")
	}
	failed := len(seen)
	clear(seen)
	second, stop := context.WithCancel(ctx)
	calls := 0
	if err := Consume(second, brokers, 0, 1, 100, func(_ context.Context, reqs []debt.Request) error {
		if calls++; calls == 1 {
			return errors.New("still down")
		}
		if note(reqs) {
			stop()
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if len(seen) != 50 {
		t.Fatalf("the first worker failed on %d; the next saw only %d of 50", failed, len(seen))
	}
	cl, err := kgo.NewClient(kgo.SeedBrokers(brokers...), kgo.ConsumeTopics(Rejected), kgo.ConsumeResetOffset(kgo.NewOffset().AtStart()))
	if err != nil {
		t.Fatal(err)
	}
	defer cl.Close()
	for ctx.Err() == nil {
		for _, r := range cl.PollFetches(ctx).Records() {
			if string(r.Value) == "not json "+ns {
				return
			}
		}
	}
	t.Fatal("the unreadable message was dropped")
}

// An API that thinks there is one cell sends everything to cell 0. Workers that know there are two must not pay from there.
func TestWrongCellIsPassedOn(t *testing.T) {
	addr := os.Getenv("SETTLED_TEST_KAFKA")
	if addr == "" {
		t.Skip("set SETTLED_TEST_KAFKA to a throwaway broker")
	}
	brokers := strings.Split(addr, ",")
	ctx, cancel := context.WithTimeout(context.Background(), 40*time.Second)
	defer cancel()
	if err := Create(ctx, brokers, 2, 4, 1); err != nil {
		t.Fatal(err)
	}
	p, err := NewProducer(brokers, 1)
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close()
	ns := fmt.Sprint("w", time.Now().UnixNano())
	var reqs []debt.Request
	for i := range 40 {
		reqs = append(reqs, debt.Request{Namespace: ns, Debt: fmt.Sprint(i), Terms: []byte(`{}`)})
	}
	if err := errors.Join(p.Publish(ctx, reqs)...); err != nil {
		t.Fatal(err)
	}
	var mu sync.Mutex
	seen := map[string]int{}
	var wg sync.WaitGroup
	for cell := range 2 {
		wg.Go(func() {
			Consume(ctx, brokers, cell, 2, 100, func(_ context.Context, reqs []debt.Request) error {
				mu.Lock()
				defer mu.Unlock()
				for _, r := range reqs {
					if r.Namespace != ns {
						continue
					}
					if store.Number(r.Key(), 2) != cell {
						t.Errorf("cell %d was given debt %s", cell, r.Debt)
					}
					seen[r.Debt]++
				}
				if len(seen) == 40 {
					cancel()
				}
				return nil
			})
		})
	}
	wg.Wait()
	if len(seen) != 40 {
		t.Errorf("only %d of 40 arrived", len(seen))
	}
}
