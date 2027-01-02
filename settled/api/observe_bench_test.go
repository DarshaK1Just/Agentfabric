package api

import (
	"io"
	"net/http"
	"net/http/httptest"
	"testing"

	sdktrace "go.opentelemetry.io/otel/sdk/trace"

	"github.com/DarshaK1Just/Agentfabric/settled/telemetry"
)

type nowhere struct{ h http.Header }

func (n nowhere) Header() http.Header         { return n.h }
func (n nowhere) Write(b []byte) (int, error) { return io.Discard.Write(b) }
func (n nowhere) WriteHeader(int)             {}

// What observing adds to one call: run with go test -run=^$ -bench=Observe -benchmem ./api
// The sampled case records spans and drops them, so it leaves out sending them.
func BenchmarkObserve(b *testing.B) {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/debts", func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusAccepted) })
	r := httptest.NewRequest(http.MethodPost, "/v1/debts", nil)
	w := nowhere{http.Header{}}
	run := func(name string, f func()) {
		b.Run(name, func(b *testing.B) {
			for b.Loop() {
				f()
			}
		})
	}
	observed := func() { observe(mux, w, r) }
	run("bare", func() { mux.ServeHTTP(w, r) })
	run("tracing off", observed)
	was := telemetry.Tracer
	defer func() { telemetry.Tracer = was }()
	for _, c := range []struct {
		name    string
		sampler sdktrace.Sampler
	}{{"not sampled", sdktrace.NeverSample()}, {"sampled", sdktrace.AlwaysSample()}} {
		telemetry.Tracer = sdktrace.NewTracerProvider(sdktrace.WithSampler(c.sampler)).Tracer("bench")
		run(c.name, observed)
	}
}
