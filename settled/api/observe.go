package api

import (
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promauto"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"

	"github.com/DarshaK1Just/Agentfabric/settled/telemetry"
)

// Its count is the request rate. The route is the pattern, never the address asked for, so callers cannot make new series.
var served = promauto.NewHistogramVec(prometheus.HistogramOpts{Name: "settled_http_seconds", Help: "Time to answer, by route and status code.",
	Buckets: prometheus.ExponentialBuckets(0.002, 2, 13)}, []string{"route", "code"})

type answered struct {
	http.ResponseWriter
	code int
}

func (a *answered) WriteHeader(code int) {
	a.code = code
	a.ResponseWriter.WriteHeader(code)
}

// Unwrap lets http.MaxBytesReader and http.ResponseController reach the real writer.
func (a *answered) Unwrap() http.ResponseWriter { return a.ResponseWriter }

// observe measures and traces every call that reaches the mux.
func observe(mux *http.ServeMux, w http.ResponseWriter, r *http.Request) {
	begin := time.Now()
	_, route := mux.Handler(r)
	if route == "" {
		route = "other"
	}
	ctx := telemetry.Propagator.Extract(r.Context(), propagation.HeaderCarrier(r.Header))
	ctx, span := telemetry.Tracer.Start(ctx, route, trace.WithSpanKind(trace.SpanKindServer))
	defer span.End()
	a := &answered{w, http.StatusOK}
	mux.ServeHTTP(a, r.WithContext(ctx))
	if span.IsRecording() {
		_, path, _ := strings.Cut(route, " ")
		span.SetAttributes(attribute.String("http.request.method", r.Method), attribute.String("http.route", path), attribute.Int("http.response.status_code", a.code))
		if a.code >= 500 {
			span.SetStatus(codes.Error, http.StatusText(a.code))
		}
	}
	served.WithLabelValues(route, strconv.Itoa(a.code)).Observe(time.Since(begin).Seconds())
}
