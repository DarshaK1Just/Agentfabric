package queue

import (
	"context"
	"errors"
	"fmt"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/twmb/franz-go/pkg/kgo"

	"github.com/DarshaK1Just/Agentfabric/settled/debt"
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
		if err := Create(ctx, brokers, 4, 1); err != nil {
			t.Fatal(err)
		}
	}
	p, err := NewProducer(brokers)
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close()
	ns := fmt.Sprint("q", time.Now().UnixNano())
	if err := p.cl.ProduceSync(ctx, &kgo.Record{Key: []byte(ns), Value: []byte("not json " + ns)}).FirstErr(); err != nil {
		t.Fatal(err)
	}
	for i := range 50 {
		if err := p.Publish(ctx, debt.Request{Namespace: ns, Debt: fmt.Sprint(i), Terms: []byte(`{}`)}); err != nil {
			t.Fatal(err)
		}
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
	Consume(first, brokers, 100, func(_ context.Context, reqs []debt.Request) error {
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
	if err := Consume(second, brokers, 100, func(_ context.Context, reqs []debt.Request) error {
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
