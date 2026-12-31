package provider

import (
	"encoding/json"
	"fmt"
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

	mu     sync.Mutex
	byKey  map[string][]byte
	Ledger map[string][]Payment // namespace/debt -> every payment really made
}

type Payment struct {
	Terms json.RawMessage `json:"terms"`
	Key   string          `json:"key"`
}

func (f *Fake) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /pay", f.pay)
	mux.HandleFunc("GET /ledger", func(w http.ResponseWriter, r *http.Request) {
		ns, out := r.URL.Query().Get("namespace")+"/", map[string][]Payment{}
		f.mu.Lock()
		for name, paid := range f.Ledger {
			if len(name) > len(ns) && name[:len(ns)] == ns {
				out[name[len(ns):]] = append([]Payment(nil), paid...)
			}
		}
		f.mu.Unlock()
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
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.Ledger == nil {
		f.Ledger, f.byKey = map[string][]Payment{}, map[string][]byte{}
	}
	if old, seen := f.byKey[key]; seen && f.HonoursKeys && key != "" {
		return old
	}
	name := p.Namespace + "/" + p.Debt
	f.Ledger[name] = append(f.Ledger[name], Payment{p.Terms, key})
	reply, _ := json.Marshal(map[string]any{"id": fmt.Sprintf("pay_%.12s_%d", key, len(f.Ledger[name])), "terms": p.Terms})
	f.byKey[key] = reply
	return reply
}
