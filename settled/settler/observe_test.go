package settler

import (
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus/testutil"
	"go.opentelemetry.io/otel"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	"go.opentelemetry.io/otel/trace"

	"github.com/DarshaK1Just/Agentfabric/settled/store"
	"github.com/DarshaK1Just/Agentfabric/settled/storetest"
)

func TestClaimsOutcomesAndSpans(t *testing.T) {
	spans := tracetest.NewSpanRecorder()
	otel.SetTracerProvider(sdktrace.NewTracerProvider(sdktrace.WithSpanProcessor(spans)))
	s, reqs := storetest.Open(t), requests(unique(t), 1)
	reqs[0].Trace = trace.NewSpanContext(trace.SpanContextConfig{TraceID: trace.TraceID{7}, SpanID: trace.SpanID{8}, TraceFlags: trace.FlagsSampled})
	claimed, settled := testutil.ToFloat64(claims.WithLabelValues("new")), testutil.ToFloat64(outcomes.WithLabelValues(store.Settled))

	st := New(s, &scripted{do: paid}, true, 2)
	if err := st.Settle(ctx, reqs); err != nil {
		t.Fatal(err)
	}
	st.Close()

	if got := testutil.ToFloat64(claims.WithLabelValues("new")) - claimed; got != 1 {
		t.Errorf("claims rose by %v", got)
	}
	if got := testutil.ToFloat64(outcomes.WithLabelValues(store.Settled)) - settled; got != 1 {
		t.Errorf("settled rose by %v", got)
	}
	var names []string
	for _, span := range spans.Ended() {
		if span.SpanContext().TraceID() == reqs[0].Trace.TraceID() {
			names = append(names, span.Name())
		}
	}
	if len(names) != 3 || names[0] != "claim" || names[1] != "provider pay" || names[2] != "record" {
		t.Errorf("spans: %v", names)
	}
}

// A sweep that gives up on a debt counts it, although it hands back nothing to send.
func TestSweepCountsUnsure(t *testing.T) {
	s, reqs := storetest.Open(t), requests(unique(t), 2)
	if _, err := s.Claim(ctx, reqs, time.Millisecond); err != nil {
		t.Fatal(err)
	}
	time.Sleep(20 * time.Millisecond)
	jobs, unsure, err := s.Overdue(ctx, 10, time.Second, false, time.Hour, 3)
	if err != nil || len(jobs) != 0 || unsure != 2 {
		t.Fatalf("jobs %d, unsure %d, %v", len(jobs), unsure, err)
	}
	if n, err := s.Unsure(ctx); err != nil || n != 2 {
		t.Fatalf("waiting for a person: %d %v", n, err)
	}
}
