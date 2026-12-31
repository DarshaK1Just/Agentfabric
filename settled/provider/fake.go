package provider

import (
	"encoding/json"
	"fmt"
	"hash/maphash"
	"math/rand/v2"
	"net/http"
	"sync"
	"time"
)

// Fake is a payment provider that misbehaves on purpose and remembers the truth. Its ledger, not our database, is the judge.
type Fake struct {
	HonoursKeys bool
	Latency     time.Duration // typical; one in a hundred takes ten times as long
	LoseReply   float64       // it pays, then the connection drops
	FailBefore  float64       // it answers 503 without paying, which the caller cannot tell apart from the above

	parts [64]part
}

type part struct {
	sync.Mutex
	paid map[string]*Paid
}

// Paid is every payment made for one debt.
type Paid struct {
	Times int             `json:"times"`
	Terms json.RawMessage `json:"terms"` // of the first payment
	key   string
}

var seed = maphash.MakeSeed()

func (f *Fake) part(name string) *part { return &f.parts[maphash.String(seed, name)%64] }

// Paid says what was really paid for a debt.
func (f *Fake) Paid(namespace, debt string) Paid {
	name := namespace + "/" + debt
	p := f.part(name)
	p.Lock()
	defer p.Unlock()
	if e := p.paid[name]; e != nil {
		return *e
	}
	return Paid{}
}

func (f *Fake) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /pay", f.pay)
	mux.HandleFunc("POST /ledger", func(w http.ResponseWriter, r *http.Request) {
		var q struct {
			Namespace string   `json:"namespace"`
			Debts     []string `json:"debts"`
		}
		if json.NewDecoder(r.Body).Decode(&q) != nil {
			http.Error(w, "bad request", http.StatusBadRequest)
			return
		}
		out := make([]Paid, len(q.Debts))
		for i, d := range q.Debts {
			out[i] = f.Paid(q.Namespace, d)
		}
		json.NewEncoder(w).Encode(out)
	})
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) { fmt.Fprintln(w, "ok") })
	return mux
}

func (f *Fake) pay(w http.ResponseWriter, r *http.Request) {
	var p payment
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 64<<10)).Decode(&p); err != nil {
		http.Error(w, "bad request", http.StatusUnprocessableEntity)
		return
	}
	wait := f.Latency/2 + time.Duration(rand.Float64()*float64(f.Latency))
	if rand.IntN(100) == 0 {
		wait *= 10
	}
	time.Sleep(wait)
	if rand.Float64() < f.FailBefore {
		http.Error(w, "try later", http.StatusServiceUnavailable)
		return
	}
	reply := f.record(p, r.Header.Get("Idempotency-Key"))
	if rand.Float64() < f.LoseReply {
		panic(http.ErrAbortHandler) // drops the connection without a reply
	}
	w.Write(reply)
}

func (f *Fake) record(p payment, key string) []byte {
	name := p.Namespace + "/" + p.Debt
	at := f.part(name)
	at.Lock()
	defer at.Unlock()
	if at.paid == nil {
		at.paid = map[string]*Paid{}
	}
	e := at.paid[name]
	switch {
	case e == nil:
		e = &Paid{1, p.Terms, key}
		at.paid[name] = e
	case !f.HonoursKeys || key != e.key:
		e.Times++
	}
	return fmt.Appendf(nil, `{"id":"pay_%.12s_%d"}`, key, e.Times)
}
