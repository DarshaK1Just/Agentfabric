package telemetry

import (
	"context"
	"testing"
	"time"

	"go.opentelemetry.io/otel"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	"go.opentelemetry.io/otel/trace"
)

func TestChildOnlyJoinsKeptTraces(t *testing.T) {
	spans := tracetest.NewSpanRecorder()
	otel.SetTracerProvider(sdktrace.NewTracerProvider(sdktrace.WithSpanProcessor(spans)))
	parent := trace.NewSpanContext(trace.SpanContextConfig{TraceID: trace.TraceID{1}, SpanID: trace.SpanID{2}})

	Child(trace.SpanContext{}, "no parent", time.Now())
	Child(parent, "parent not kept", time.Now())
	Child(parent.WithTraceFlags(trace.FlagsSampled), "kept", time.Now())

	got := spans.Ended()
	if len(got) != 1 || got[0].Name() != "kept" || got[0].SpanContext().TraceID() != parent.TraceID() {
		t.Fatalf("got %v", got)
	}
}

func TestStartWithoutAnEndpointDoesNothing(t *testing.T) {
	t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
	stop, err := Start(context.Background(), "x")
	if err != nil {
		t.Fatal(err)
	}
	stop()
}
