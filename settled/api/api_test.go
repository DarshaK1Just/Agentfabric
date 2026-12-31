package api

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/DarshaK1Just/Agentfabric/settled/cache"
	"github.com/DarshaK1Just/Agentfabric/settled/debt"
	"github.com/DarshaK1Just/Agentfabric/settled/provider"
	"github.com/DarshaK1Just/Agentfabric/settled/settler"
	"github.com/DarshaK1Just/Agentfabric/settled/store"
	"github.com/DarshaK1Just/Agentfabric/settled/storetest"
)

func call(h http.Handler, method, path, token, body string) (int, map[string]any) {
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	r.Header.Set("Authorization", "Bearer "+token)
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	out := map[string]any{}
	json.Unmarshal(w.Body.Bytes(), &out)
	return w.Code, out
}

func TestQueueSide(t *testing.T) {
	var got []debt.Request
	broken := false
	s := &Server{Token: "secret", Room: make(chan struct{}, 1), Publish: func(_ context.Context, reqs []debt.Request) []error {
		errs := make([]error, len(reqs))
		if broken {
			for i := range errs {
				errs[i] = errors.New("down")
			}
			return errs
		}
		got = append(got, reqs...)
		return errs
	}}
	h, ok := s.Handler(), `{"namespace":"n","debt":"d","terms":{"b":1,"a":2}}`
	for _, c := range []struct {
		token, body string
		want        int
	}{{"wrong", ok, 401}, {"", ok, 401}, {"secret", ok, 202}, {"secret", `{"namespace":"n"}`, 400}, {"secret", `{"x":1}`, 400},
		{"secret", `{"namespace":"n","debt":"d","terms":{"a":1.5}}`, 400}, {"secret", strings.Repeat("x", 30000), 400}} {
		if code, _ := call(h, "POST", "/v1/debts", c.token, c.body); code != c.want {
			t.Errorf("%.50s with %q: %d, want %d", c.body, c.token, code, c.want)
		}
	}
	if len(got) != 1 || string(got[0].Terms) != `{"a":2,"b":1}` {
		t.Errorf("published %+v", got)
	}
	batch := `{"requests":[{"namespace":"n","debt":"x","terms":{}},{"namespace":"n","debt":"","terms":{}},{"namespace":"n","debt":"y","terms":{}}]}`
	answers := func() (out []string) {
		_, body := call(h, "POST", "/v1/debts/batch", "secret", batch)
		list, _ := body["answers"].([]any)
		for _, a := range list {
			out = append(out, a.(map[string]any)["state"].(string))
		}
		return
	}
	if a := answers(); !slices.Equal(a, []string{"accepted", "invalid", "accepted"}) || len(got) != 3 || got[2].Debt != "y" {
		t.Errorf("batch: %v, published %+v", a, got)
	}
	for _, bad := range []string{`{"requests":[]}`, `[]`, `{"requests":[` + strings.Repeat(`{},`, 1000) + `{}]}`} {
		if code, _ := call(h, "POST", "/v1/debts/batch", "secret", bad); code != 400 {
			t.Errorf("%.30s gave %d", bad, code)
		}
	}
	broken, got = true, got[:1]
	if a := answers(); !slices.Equal(a, []string{"unknown", "invalid", "unknown"}) {
		t.Errorf("batch with Kafka down: %v", a)
	}
	if code, _ := call(h, "POST", "/v1/debts", "secret", ok); code != 503 {
		t.Errorf("Kafka down gave %d", code)
	}
	s.Room <- struct{}{}
	if code, _ := call(h, "POST", "/v1/debts", "secret", ok); code != 503 || len(got) != 1 {
		t.Errorf("a full server gave %d", code)
	}
	if code, _ := call((&Server{Room: make(chan struct{}, 1)}).Handler(), "POST", "/v1/debts", "", ok); code != 401 {
		t.Errorf("a server without a token let someone in: %d", code)
	}
}

func TestDirectSide(t *testing.T) {
	db := storetest.Open(t)
	fake := &provider.Fake{}
	srv := httptest.NewServer(fake.Handler())
	defer srv.Close()
	st := settler.New(db, provider.New(srv.URL, time.Second, 4), false, 4)
	defer st.Close()
	h := (&Server{Store: store.Cells{db}, Token: "secret", Room: make(chan struct{}, 9), Settle: func(ctx context.Context, r debt.Request) error { return st.Settle(ctx, []debt.Request{r}) }}).Handler()
	ns := fmt.Sprint("api-", time.Now().UnixNano())
	ask := func(name string, amount int) (int, map[string]any) {
		return call(h, "POST", "/v1/debts", "secret", fmt.Sprintf(`{"namespace":%q,"debt":%q,"terms":{"amount":%d}}`, ns, name, amount))
	}
	for i, want := range []int{200, 200} {
		if code, out := ask("a", 5); code != want || out["state"] != "settled" {
			t.Fatalf("ask %d: %d %v", i, code, out)
		}
	}
	if code, _ := ask("a", 6); code != 409 {
		t.Errorf("other terms gave %d", code)
	}
	if n := fake.Paid(ns, "a").Times; n != 1 {
		t.Errorf("paid %d times", n)
	}
	fake.LoseReply = 1
	if _, out := ask("b", 5); out["state"] != "unsure" {
		t.Errorf("a lost reply gave %v", out)
	}
	where := fmt.Sprintf("/v1/debts?namespace=%s&debt=", ns)
	if code, _ := call(h, "GET", where+"nope", "secret", ""); code != 404 {
		t.Errorf("unknown debt gave %d", code)
	}
	resolve := func(name, rest string) int {
		code, _ := call(h, "POST", "/v1/resolve", "secret", fmt.Sprintf(`{"namespace":%q,"debt":%q%s}`, ns, name, rest))
		return code
	}
	for _, c := range []struct {
		name, rest string
		want       int
	}{{"b", ``, 400}, {"b", `,"happened":true,"by":" "`, 400}, {"a", `,"happened":false,"by":"Asha"`, 409},
		{"b", `,"happened":true,"by":"Asha"`, 204}, {"b", `,"happened":false,"by":"Asha"`, 409}} {
		if got := resolve(c.name, c.rest); got != c.want {
			t.Errorf("resolve %s%s: %d, want %d", c.name, c.rest, got, c.want)
		}
	}
	if _, out := call(h, "GET", where+"b", "secret", ""); out["state"] != "settled" || out["proof"] != "person" {
		t.Errorf("after a person looked: %v", out)
	}
}

// A repeat of a finished debt is answered from memory. Other terms are not: that conflict has to be recorded.
func TestRememberedAnswers(t *testing.T) {
	addr := os.Getenv("SETTLED_TEST_REDIS")
	if addr == "" {
		if os.Getenv("SETTLED_REQUIRE_FULL") != "" {
			t.Fatal("SETTLED_TEST_REDIS is required")
		}
		t.Skip("set SETTLED_TEST_REDIS to a throwaway Redis")
	}
	c, err := cache.Open(addr)
	if err != nil {
		t.Fatal(err)
	}
	ns := fmt.Sprint("cache-", time.Now().UnixNano())
	job := func(name string) store.Job {
		return store.Job{Key: debt.Key(ns, name), Namespace: ns, Debt: name, Terms: json.RawMessage(`{"amount":5}`), Attempt: 1}
	}
	c.Learned([]store.Result{{Job: job("done"), State: store.Settled, Record: json.RawMessage(`{"id":1}`)},
		{Job: job("open"), State: store.Sending}, {Job: job("doubt"), State: store.Unsure}})
	published := 0
	s := &Server{Cache: c, Token: "secret", Room: make(chan struct{}, 9), Publish: func(_ context.Context, r []debt.Request) []error {
		published += len(r)
		return make([]error, len(r))
	}}
	ask := func(name string, amount int) (int, any) {
		code, out := call(s.Handler(), "POST", "/v1/debts", "secret", fmt.Sprintf(`{"namespace":%q,"debt":%q,"terms":{"amount":%d}}`, ns, name, amount))
		return code, out["state"]
	}
	for i, c := range []struct {
		name      string
		amount    int
		code      int
		state     string
		published int
	}{{"done", 5, 200, "settled", 0}, {"done", 6, 202, "accepted", 1}, {"open", 5, 202, "accepted", 2}, {"doubt", 5, 202, "accepted", 3}, {"new", 5, 202, "accepted", 4}} {
		if code, state := ask(c.name, c.amount); code != c.code || state != c.state || published != c.published {
			t.Errorf("%d: %d %v, published %d", i, code, state, published)
		}
	}
	c.Close() // Redis is gone
	if code, state := ask("done", 5); code != 202 || state != "accepted" {
		t.Errorf("without Redis: %d %v", code, state)
	}
}
