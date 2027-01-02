package queue

import (
	"context"
	"errors"
	"fmt"
	"os"
	"strings"
	"testing"
	"time"

	"go.opentelemetry.io/otel"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"

	"github.com/DarshaK1Just/Agentfabric/settled/debt"
	"github.com/DarshaK1Just/Agentfabric/settled/store"
	"github.com/DarshaK1Just/Agentfabric/settled/telemetry"
)

// The trace of a request survives Kafka, and the lag is what has not been read.
func TestTraceAndLag(t *testing.T) {
	addr := os.Getenv("SETTLED_TEST_KAFKA")
	if addr == "" {
		if os.Getenv("SETTLED_REQUIRE_FULL") != "" {
			t.Fatal("SETTLED_TEST_KAFKA is required")
		}
		t.Skip("set SETTLED_TEST_KAFKA to a throwaway broker")
	}
	otel.SetTracerProvider(sdktrace.NewTracerProvider())
	brokers := strings.Split(addr, ",")
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	// A number of cells no other test uses, so the last cell's topic holds only what is sent here.
	const cells = 7
	if err := Create(ctx, brokers, cells, 4, 1); err != nil {
		t.Fatal(err)
	}
	p, err := NewProducer(brokers, cells)
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close()
	before, err := p.Lag(ctx)
	if err != nil {
		t.Fatal(err)
	}

	var reqs []debt.Request
	ns := fmt.Sprint("o", time.Now().UnixNano())
	for i := 0; len(reqs) < 20; i++ {
		r := debt.Request{Namespace: ns, Debt: fmt.Sprint(i), Terms: []byte(`{}`)}
		if store.Number(r.Key(), cells) == cells-1 {
			reqs = append(reqs, r)
		}
	}
	asked, span := telemetry.Tracer.Start(ctx, "ask")
	defer span.End()
	if err := errors.Join(p.Publish(asked, reqs)...); err != nil {
		t.Fatal(err)
	}
	waiting, err := p.Lag(ctx)
	if err != nil || waiting[cells-1]-before[cells-1] != 20 {
		t.Fatalf("lag went from %v to %v: %v", before, waiting, err)
	}

	run, stop := context.WithCancel(ctx)
	defer stop()
	traced := 0
	err = Consume(run, brokers, cells-1, cells, 100, func(_ context.Context, got []debt.Request) error {
		for _, r := range got {
			if r.Namespace == ns && r.Trace.TraceID() == span.SpanContext().TraceID() && r.Trace.IsSampled() {
				traced++
			}
		}
		if traced == 20 {
			stop()
		}
		return nil
	})
	if err != nil || traced != 20 {
		t.Fatalf("%d of 20 arrived with their trace: %v", traced, err)
	}
	if after, err := p.Lag(ctx); err != nil || after[cells-1] > before[cells-1] {
		t.Fatalf("lag after reading: %v %v", after, err)
	}
}
