// Package telemetry traces a debt from the API through Kafka to the worker. Without an OTLP endpoint it does nothing.
package telemetry

import (
	"context"
	"os"
	"time"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/trace"
)

// Tracer makes the spans of this program.
var Tracer = otel.Tracer("github.com/DarshaK1Just/Agentfabric/settled")

// Propagator reads and writes the W3C traceparent, in HTTP headers and in Kafka record headers.
var Propagator = propagation.TraceContext{}

// Start sends spans to OTEL_EXPORTER_OTLP_ENDPOINT, over HTTP. The standard OTEL_TRACES_SAMPLER variables choose how many traces
// are kept. Call the returned function before leaving, to send what is still waiting.
func Start(ctx context.Context, service string) (func(), error) {
	if os.Getenv("OTEL_EXPORTER_OTLP_ENDPOINT") == "" {
		return func() {}, nil
	}
	exporter, err := otlptracehttp.New(ctx)
	if err != nil {
		return nil, err
	}
	p := sdktrace.NewTracerProvider(sdktrace.WithBatcher(exporter),
		sdktrace.WithResource(resource.NewSchemaless(attribute.String("service.name", service))))
	otel.SetTracerProvider(p)
	return func() {
		end, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		p.Shutdown(end)
	}, nil
}

// Child records a span for work that began at `start` and has just ended. It does nothing unless the parent's trace is kept,
// so callers may use it on every debt of a large batch.
func Child(parent trace.SpanContext, name string, start time.Time, attrs ...attribute.KeyValue) {
	if !parent.IsSampled() {
		return
	}
	_, span := Tracer.Start(trace.ContextWithRemoteSpanContext(context.Background(), parent), name,
		trace.WithTimestamp(start), trace.WithAttributes(attrs...))
	span.End()
}
