// Package load asks for many debts at a fixed pace, several times each, then checks every answer against the provider's ledger.
package load

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/rand/v2"
	"net"
	"net/http"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/DarshaK1Just/Agentfabric/settled/provider"
	"github.com/DarshaK1Just/Agentfabric/settled/store"
)

type Plan struct {
	API, Provider, Token, Run string
	Rate                      int           // requests a second, whether or not earlier ones have been answered
	For                       time.Duration //
	Batch                     int           // requests in one call
	Copies                    int           // how many agents ask for the same debt
	Conflicts                 float64       // share of debts where the last agent asks for a different amount
	Repeats                   float64       // share of requests that ask again for a debt from some seconds ago
	Drain                     time.Duration // how long to wait for final answers
	Tries                     int           // how often an agent asks again after a failure
}

type Report struct {
	Run           string             `json:"run"`
	Offered       int                `json:"offered_per_second"`
	Batch         int                `json:"requests_per_call"`
	Requests      int                `json:"requests"`
	Accepted      int64              `json:"accepted"`
	GaveUp        int64              `json:"gave_up"`
	AskedAgain    int                `json:"asked_again"`
	Why           map[string]int     `json:"asked_again_because"`
	AcceptedRate  float64            `json:"accepted_per_second"`
	Latency       map[string]float64 `json:"answer_ms_from_planned_start"`
	Debts         int                `json:"debts_accepted"`
	States        map[string]int     `json:"final_states"`
	DrainSeconds  float64            `json:"seconds_until_all_final"`
	SettledRate   float64            `json:"debts_final_per_second"`
	PaidTwice     int                `json:"paid_twice"`
	Missing       int                `json:"accepted_but_unknown"`
	NotFinal      int                `json:"accepted_but_not_final"`
	FalseClaims   int                `json:"said_settled_but_not_paid"`
	WrongTerms    int                `json:"paid_on_other_terms_than_recorded"`
	WronglyDenied int                `json:"said_refused_but_paid"`
	Passed        bool               `json:"passed"`
}

type runner struct {
	Plan
	hc       *http.Client
	accepted []atomic.Bool
	asked    []atomic.Int32
	mu       sync.Mutex
	why      map[string]int
}

type request struct {
	Namespace string `json:"namespace"`
	Debt      string `json:"debt"`
	Terms     terms  `json:"terms"`
}

type terms struct {
	Amount   int    `json:"amount"`
	Currency string `json:"currency"`
}

func Run(ctx context.Context, p Plan) (Report, error) {
	p.Batch = max(1, p.Batch)
	total := int(float64(p.Rate) * p.For.Seconds())
	fresh := total - int(float64(total)*p.Repeats)
	debts := max(1, fresh/p.Copies)
	r := &runner{Plan: p, accepted: make([]atomic.Bool, debts), asked: make([]atomic.Int32, debts), why: map[string]int{},

		// Asking again is always safe, so a short wait beats a long one: one lost packet can otherwise cost many seconds.
		hc: &http.Client{Timeout: 3 * time.Second, Transport: &http.Transport{DialContext: (&net.Dialer{Timeout: time.Second}).DialContext, MaxIdleConns: 4000, MaxIdleConnsPerHost: 4000}}}
	order := plan(p, total, debts)
	total = len(order)
	out := Report{Run: p.Run, Offered: p.Rate, Batch: p.Batch, Requests: total, Debts: 0}
	calls := (total + p.Batch - 1) / p.Batch
	waits := make([]float64, calls)
	var yes, no atomic.Int64
	var wg sync.WaitGroup
	begin := time.Now()
	for i := range calls {
		at := begin.Add(time.Duration(float64(i*p.Batch) / float64(p.Rate) * float64(time.Second)))
		if wait := time.Until(at); wait > 0 {
			time.Sleep(wait)
		}
		if ctx.Err() != nil {
			return out, ctx.Err()
		}
		wg.Go(func() {
			left := order[i*p.Batch : min(total, (i+1)*p.Batch)]
			reqs := make([]request, len(left))
			for n, d := range left {
				reqs[n] = r.request(int(d))
			}
			for try := 0; ; try++ {
				ok, why := r.ask(ctx, reqs)
				var again []request
				var againFor []int32
				for n, good := range ok {
					if good {
						yes.Add(1)
						r.accepted[left[n]].Store(true)
					} else {
						again, againFor = append(again, reqs[n]), append(againFor, left[n])
					}
				}
				reqs, left = again, againFor
				if len(reqs) == 0 {
					break
				}
				if try+1 >= p.Tries {
					no.Add(int64(len(reqs)))
					break
				}
				r.mu.Lock()
				r.why[why] += len(reqs)
				r.mu.Unlock()
				time.Sleep(time.Duration((0.5 + rand.Float64()) * float64(200*time.Millisecond<<min(try, 4))))
			}
			waits[i] = float64(time.Since(at).Microseconds()) / 1000
		})
	}
	wg.Wait()
	offered := time.Since(begin)
	out.Accepted, out.GaveUp, out.Why = yes.Load(), no.Load(), r.why
	for _, n := range r.why {
		out.AskedAgain += n
	}
	out.AcceptedRate = float64(int(float64(out.Accepted)/offered.Seconds()*10)) / 10
	slices.Sort(waits)
	out.Latency = map[string]float64{"p50": waits[calls/2], "p99": waits[calls*99/100], "max": waits[calls-1]}
	return out, r.audit(ctx, &out, begin, offered)
}

// plan lists which debt each request is for. Copies of a debt are asked for at nearly the same moment, repeats some seconds later.
func plan(p Plan, total, debts int) []int32 {
	order := make([]int32, 0, total)
	next, gap := 0, 3*p.Rate
	fresh := debts * p.Copies
	for next < fresh || len(order) < total {
		if past := (len(order) - gap) / p.Copies; next >= fresh || past > 0 && rand.Float64() < p.Repeats {
			if past <= 0 {
				break
			}
			order = append(order, int32(rand.IntN(min(past, next/p.Copies))))
			continue
		}
		order = append(order, int32(next/p.Copies))
		next++
	}
	for i := range order {
		j := min(len(order)-1, i+rand.IntN(p.Copies*20+1))
		order[i], order[j] = order[j], order[i]
	}
	return order
}

func (r *runner) request(d int) request {
	amount := 100 + d%900
	if int(r.asked[d].Add(1)) == r.Copies && float64(d%1000) < r.Conflicts*1000 {
		amount += 1000
	}
	return request{r.Run, name(d), terms{amount, "INR"}}
}

func name(d int) string { return fmt.Sprintf("refund:%07d", d) }

// api picks one of the comma separated addresses, as a load balancer would.
func (r *runner) api() string {
	all := strings.Split(r.API, ",")
	return all[rand.IntN(len(all))]
}

// ask says which requests were accepted, and why the others were not.
func (r *runner) ask(ctx context.Context, reqs []request) ([]bool, string) {
	ok := make([]bool, len(reqs))
	if r.Batch == 1 {
		code, answer, why := r.post(ctx, r.api()+"/v1/debts", reqs[0])
		ok[0] = why == "" && (code < 300 || code == http.StatusConflict)
		if why == "" {
			why = fmt.Sprintf("%d %s", code, bytes.TrimSpace(answer[:min(len(answer), 200)]))
		}
		return ok, why
	}
	code, answer, why := r.post(ctx, r.api()+"/v1/debts/batch", map[string]any{"requests": reqs})
	if why != "" || code != http.StatusOK {
		if why == "" {
			why = fmt.Sprintf("%d %s", code, bytes.TrimSpace(answer[:min(len(answer), 200)]))
		}
		return ok, why
	}
	var got struct {
		Answers []struct{ State string } `json:"answers"`
	}
	if json.Unmarshal(answer, &got) != nil || len(got.Answers) != len(reqs) {
		return ok, "unreadable answer"
	}
	for i, a := range got.Answers {
		ok[i] = a.State != "unknown" && a.State != "invalid"
	}
	return ok, "some not accepted"
}

func (r *runner) post(ctx context.Context, url string, in any) (int, []byte, string) {
	body, _ := json.Marshal(in)
	req, _ := http.NewRequestWithContext(ctx, http.MethodPost, url, bytes.NewReader(body))
	req.Header.Set("Authorization", "Bearer "+r.Token)
	resp, err := r.hc.Do(req)
	if op := (*net.OpError)(nil); errors.As(err, &op) && op.Op == "dial" {
		return 0, nil, "could not connect"
	}
	if ne, ok := err.(net.Error); ok && ne.Timeout() {
		return 0, nil, "no answer in time"
	}
	if err != nil {
		return 0, nil, "connection broke"
	}
	defer resp.Body.Close()
	answer, err := io.ReadAll(resp.Body)
	if err != nil {
		return 0, nil, "connection broke"
	}
	return resp.StatusCode, answer, ""
}

// audit waits for final answers and compares each with the provider's ledger, which alone knows what was paid.
func (r *runner) audit(ctx context.Context, out *Report, begin time.Time, offered time.Duration) error {
	type seen struct {
		state string
		terms string
	}
	var names []string
	for d := range r.accepted {
		if r.accepted[d].Load() {
			names = append(names, name(d))
		}
	}
	out.Debts = len(names)
	rows := make(map[string]seen, len(names))
	var mu sync.Mutex
	each := func(names []string, f func(part []string)) {
		var wg sync.WaitGroup
		slots := make(chan struct{}, 8)
		for part := range slices.Chunk(names, 1000) {
			slots <- struct{}{}
			wg.Go(func() { defer func() { <-slots }(); f(part) })
		}
		wg.Wait()
	}
	for open := names; ; {
		var left []string
		each(open, func(part []string) {
			var got []store.Row
			code, answer, _ := r.post(ctx, r.api()+"/v1/lookup", map[string]any{"namespace": r.Run, "debts": part})
			if code == http.StatusOK {
				json.Unmarshal(answer, &got)
			}
			mu.Lock()
			defer mu.Unlock()
			for _, row := range got {
				rows[row.Debt] = seen{row.State, string(row.Terms)}
			}
			for _, n := range part {
				if s, ok := rows[n]; !ok || s.state == store.Sending {
					left = append(left, n)
				}
			}
		})
		out.DrainSeconds = time.Since(begin).Seconds()
		if open = left; len(open) == 0 || time.Since(begin) > offered+r.Drain {
			break
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(300 * time.Millisecond):
		}
	}
	out.SettledRate = float64(int(float64(out.Debts) / out.DrainSeconds))
	out.States = map[string]int{}
	var failed error
	all := make([]string, len(r.accepted)) // also debts we were told were not accepted: they must not be paid twice either
	for d := range all {
		all[d] = name(d)
	}
	each(all, func(part []string) {
		var paid []provider.Paid
		code, answer, why := r.post(ctx, r.Provider+"/ledger", map[string]any{"namespace": r.Run, "debts": part})
		mu.Lock()
		defer mu.Unlock()
		if code != http.StatusOK || json.Unmarshal(answer, &paid) != nil || len(paid) != len(part) {
			failed = fmt.Errorf("could not read the ledger: %d %s", code, why)
			return
		}
		for i, n := range part {
			if paid[i].Times > 1 {
				out.PaidTwice++
			}
			var d int
			fmt.Sscanf(n, "refund:%d", &d)
			if !r.accepted[d].Load() {
				continue
			}
			s, known := rows[n]
			if !known {
				out.Missing++
				continue
			}
			out.States[s.state]++
			switch {
			case s.state == store.Sending:
				out.NotFinal++
			case s.state == store.Settled && paid[i].Times == 0:
				out.FalseClaims++
			case s.state == store.Refused && paid[i].Times > 0:
				out.WronglyDenied++
			}
			if paid[i].Times > 0 && string(paid[i].Terms) != s.terms {
				out.WrongTerms++
			}
		}
	})
	out.Passed = failed == nil && out.Debts > 0 && out.PaidTwice+out.Missing+out.NotFinal+out.FalseClaims+out.WrongTerms+out.WronglyDenied == 0
	return failed
}
