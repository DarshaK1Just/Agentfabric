package provider

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/DarshaK1Just/Agentfabric/settled/store"
)

// dropsSecond answers the first request on each connection and drops the connection on the second, after reading it.
func dropsSecond(t *testing.T) (*httptest.Server, *atomic.Int32) {
	var seen atomic.Int32
	type conn struct{}
	srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		seen.Add(1)
		if r.Context().Value(conn{}).(*atomic.Int32).Add(1) > 1 {
			panic(http.ErrAbortHandler)
		}
		w.Write([]byte(`{}`))
	}))
	srv.Config.ConnContext = func(ctx context.Context, _ net.Conn) context.Context {
		return context.WithValue(ctx, conn{}, new(atomic.Int32))
	}
	srv.Start()
	t.Cleanup(srv.Close)
	return srv, &seen
}

func TestSendsOnce(t *testing.T) {
	srv, seen := dropsSecond(t)
	c := New(srv.URL, time.Second, 4)
	if _, err := c.Send(context.Background(), store.Job{Key: "a", Terms: []byte(`{}`)}); err != nil {
		t.Fatal(err)
	}
	if _, err := c.Send(context.Background(), store.Job{Key: "b", Terms: []byte(`{}`)}); !errors.Is(err, ErrLost) {
		t.Fatalf("got %v, want a lost reply", err)
	}
	if n := seen.Load(); n != 2 {
		t.Fatalf("the provider saw %d requests for 2 sends", n)
	}
}

// Shows the danger is real: an ordinary Go client repeats the request by itself. If this ever fails, Go changed and Send can be simpler.
func TestOrdinaryClientRepeats(t *testing.T) {
	srv, seen := dropsSecond(t)
	hc := &http.Client{Transport: &http.Transport{}}
	for range 2 {
		req, _ := http.NewRequest("POST", srv.URL, bytes.NewReader([]byte(`{}`)))
		req.Header.Set("Idempotency-Key", "k")
		if resp, err := hc.Do(req); err == nil {
			io.Copy(io.Discard, resp.Body)
			resp.Body.Close()
		}
	}
	if n := seen.Load(); n != 3 {
		t.Fatalf("the provider saw %d requests; expected the client to turn 2 into 3", n)
	}
}

func TestUnclearRepliesAreLost(t *testing.T) {
	for code, want := range map[int]error{200: ErrLost, 201: ErrLost, 302: ErrLost, 400: ErrLost, 500: ErrLost, 422: ErrRefused} {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Location", "/elsewhere")
			w.WriteHeader(code)
			w.Write([]byte("not json"))
		}))
		if _, err := New(srv.URL, time.Second, 1).Send(context.Background(), store.Job{Terms: []byte(`{}`)}); !errors.Is(err, want) {
			t.Errorf("%d: got %v want %v", code, err, want)
		}
		srv.Close()
	}
}
