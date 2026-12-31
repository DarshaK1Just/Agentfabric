// Package api is the front door. It either settles while the caller waits, or stores the request and answers at once.
package api

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promauto"

	"github.com/DarshaK1Just/Agentfabric/settled/debt"
	"github.com/DarshaK1Just/Agentfabric/settled/store"
)

var took = promauto.NewHistogramVec(prometheus.HistogramOpts{Name: "settled_request_seconds", Help: "Time to answer POST /v1/debts.",
	Buckets: prometheus.ExponentialBuckets(0.002, 2, 13)}, []string{"status"})

type Server struct {
	Store   *store.Store
	Token   string
	Publish func(context.Context, debt.Request) error   // set when Kafka is used
	Settle  func(context.Context, []debt.Request) error // used when it is not
	Room    chan struct{}                               // requests being served; when full, callers are told to come back
}

func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/debts", s.ask)
	mux.HandleFunc("GET /v1/debts", s.one)
	mux.HandleFunc("POST /v1/lookup", s.lookup)
	mux.HandleFunc("POST /v1/resolve", s.resolve)
	want := []byte("Bearer " + s.Token)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if s.Token == "" || subtle.ConstantTimeCompare([]byte(r.Header.Get("Authorization")), want) != 1 {
			fail(w, http.StatusUnauthorized, "a valid token is required")
			return
		}
		mux.ServeHTTP(w, r)
	})
}

func (s *Server) ask(w http.ResponseWriter, r *http.Request) {
	begin, status := time.Now(), "ok"
	defer func() { took.WithLabelValues(status).Observe(time.Since(begin).Seconds()) }()
	select {
	case s.Room <- struct{}{}:
		defer func() { <-s.Room }()
	default:
		status = "busy"
		w.Header().Set("Retry-After", "1")
		fail(w, http.StatusServiceUnavailable, "too busy; nothing was accepted, ask again")
		return
	}
	var req debt.Request
	if !read(w, r, &req, debt.MaxTerms+4096) {
		status = "invalid"
		return
	}
	if err := req.Check(); err != nil {
		status = "invalid"
		fail(w, http.StatusBadRequest, err.Error())
		return
	}
	if s.Publish != nil {
		if err := s.Publish(r.Context(), req); err != nil {
			status = "failed"
			fail(w, http.StatusServiceUnavailable, "not known to be accepted; asking again is safe")
			return
		}
		reply(w, http.StatusAccepted, map[string]string{"key": req.Key(), "state": "accepted"})
		return
	}
	err := s.Settle(r.Context(), []debt.Request{req})
	var rows []store.Row
	if err == nil {
		rows, err = s.Store.Lookup(r.Context(), req.Namespace, []string{req.Debt})
	}
	if err != nil || len(rows) != 1 {
		status = "failed"
		fail(w, http.StatusServiceUnavailable, "not known to be settled; asking again is safe")
		return
	}
	if string(rows[0].Terms) != string(req.Terms) {
		status = "conflict"
		reply(w, http.StatusConflict, rows[0])
		return
	}
	reply(w, http.StatusOK, rows[0])
}

func (s *Server) one(w http.ResponseWriter, r *http.Request) {
	rows, err := s.Store.Lookup(r.Context(), r.URL.Query().Get("namespace"), []string{r.URL.Query().Get("debt")})
	switch {
	case err != nil:
		fail(w, http.StatusServiceUnavailable, "cannot look it up now")
	case len(rows) == 0:
		fail(w, http.StatusNotFound, "not known here yet; a request just accepted may still be waiting")
	default:
		reply(w, http.StatusOK, rows[0])
	}
}

func (s *Server) lookup(w http.ResponseWriter, r *http.Request) {
	var q struct {
		Namespace string   `json:"namespace"`
		Debts     []string `json:"debts"`
	}
	if !read(w, r, &q, 1<<20) {
		return
	}
	if len(q.Debts) > 1000 {
		fail(w, http.StatusBadRequest, "at most 1000 debts at a time")
		return
	}
	rows, err := s.Store.Lookup(r.Context(), q.Namespace, q.Debts)
	if err != nil {
		fail(w, http.StatusServiceUnavailable, "cannot look them up now")
		return
	}
	if rows == nil {
		rows = []store.Row{}
	}
	reply(w, http.StatusOK, rows)
}

func (s *Server) resolve(w http.ResponseWriter, r *http.Request) {
	var q struct {
		Namespace string `json:"namespace"`
		Debt      string `json:"debt"`
		Happened  *bool  `json:"happened"`
		By        string `json:"by"`
	}
	if !read(w, r, &q, 8192) {
		return
	}
	if q.Happened == nil || strings.TrimSpace(q.By) == "" {
		fail(w, http.StatusBadRequest, "say whether it happened, and who looked")
		return
	}
	switch err := s.Store.Resolve(r.Context(), q.Namespace, q.Debt, *q.Happened, q.By); {
	case errors.Is(err, store.ErrUnknown):
		fail(w, http.StatusConflict, "only a debt marked unsure can be resolved")
	case err != nil:
		fail(w, http.StatusServiceUnavailable, "not known to be recorded; ask again")
	default:
		w.WriteHeader(http.StatusNoContent)
	}
}

func read(w http.ResponseWriter, r *http.Request, into any, limit int64) bool {
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, limit))
	dec.DisallowUnknownFields()
	if err := dec.Decode(into); err != nil {
		fail(w, http.StatusBadRequest, "the request is not valid JSON of the expected shape and size")
		return false
	}
	return true
}

func reply(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	json.NewEncoder(w).Encode(v)
}

func fail(w http.ResponseWriter, code int, why string) {
	reply(w, code, map[string]string{"error": why})
}
