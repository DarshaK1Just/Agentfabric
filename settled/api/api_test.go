package api

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/DarshaK1Just/Agentfabric/settled/debt"
	"github.com/DarshaK1Just/Agentfabric/settled/provider"
	"github.com/DarshaK1Just/Agentfabric/settled/settler"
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
	s := &Server{Token: "secret", Room: make(chan struct{}, 1), Publish: func(_ context.Context, r debt.Request) error {
		if broken {
			return errors.New("down")
		}
		got = append(got, r)
		return nil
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
	broken = true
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
	h := (&Server{Store: db, Token: "secret", Room: make(chan struct{}, 9), Settle: settler.New(db, provider.New(srv.URL, time.Second, 4), false, 4).Settle}).Handler()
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
	if n := len(fake.Ledger[ns+"/a"]); n != 1 {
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
