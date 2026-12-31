// Package load asks for many debts at a fixed pace, several times each, then checks every answer against the provider's ledger.
package load

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"math/rand/v2"
	"net"
	"net/http"
	"net/url"
	"slices"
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
	Copies                    int           // how many agents ask for the same debt
	Conflicts                 float64       // share of debts where the last agent asks for a different amount
	Drain                     time.Duration // how long to wait for final answers
	Tries                     int           // how often an agent asks again after a failure
}

type Report struct {
	Run           string         `json:"run"`
	Offered       int            `json:"offered_per_second"`
	Requests      int            `json:"requests"`
	Accepted      int64          `json:"accepted"`
	Rejected      int64          `json:"gave_up"`
	AskedAgain    int64          `json:"asked_again"`
	Why           map[string]int `json:"asked_again_because"`
	AcceptedRate  float64        `json:"accepted_per_second"`
	P50, P99, Max float64        `json:"-"`
	Latency       map[string]any `json:"answer_ms_from_planned_start"`
	Debts         int            `json:"debts_accepted"`
	States        map[string]int `json:"final_states"`
	DrainSeconds  float64        `json:"seconds_until_all_final"`
	SettledRate   float64        `json:"debts_final_per_second"`
	PaidTwice     int            `json:"paid_twice"`
	Missing       int            `json:"accepted_but_unknown"`
	NotFinal      int            `json:"accepted_but_not_final"`
	FalseClaims   int            `json:"said_settled_but_not_paid"`
	WrongTerms    int            `json:"paid_on_other_terms_than_recorded"`
	WronglyDenied int            `json:"said_refused_but_paid"`
	Passed        bool           `json:"passed"`
}

func Run(ctx context.Context, p Plan) (Report, error) {
	hc := &http.Client{Timeout: 15 * time.Second, Transport: &http.Transport{MaxIdleConns: 4000, MaxIdleConnsPerHost: 4000}}
	total := int(float64(p.Rate) * p.For.Seconds())
	debts := max(1, total/p.Copies)
	total = debts * p.Copies
	order := make([]int, total) // each debt is asked for by several agents at nearly the same moment
	for i := range order {
		order[i] = i / p.Copies
	}
	for i := range order {
		j := min(total-1, i+rand.IntN(p.Copies*20+1))
		order[i], order[j] = order[j], order[i]
	}
	r := Report{Run: p.Run, Offered: p.Rate, Requests: total}
	accepted := make([]atomic.Bool, debts)
	asked := make([]atomic.Int32, debts)
	waits := make([]float64, total)
	var yes, no, again atomic.Int64
	var mu sync.Mutex
	r.Why = map[string]int{}
	var wg sync.WaitGroup
	begin := time.Now()
	for i, d := range order {
		at := begin.Add(time.Duration(float64(i) / float64(p.Rate) * float64(time.Second)))
		if wait := time.Until(at); wait > 0 {
			time.Sleep(wait)
		}
		if ctx.Err() != nil {
			return r, ctx.Err()
		}
		wg.Go(func() {
			amount := 100 + d%900
			if int(asked[d].Add(1)) == p.Copies && float64(d%1000) < p.Conflicts*1000 {
				amount += 1000
			}
			body, _ := json.Marshal(map[string]any{"namespace": p.Run, "debt": name(d), "terms": map[string]any{"amount": amount, "currency": "INR"}})
			for try := 0; ; try++ {
				why := p.ask(ctx, hc, body)
				if why == "" {
					yes.Add(1)
					accepted[d].Store(true)
					break
				}
				if try+1 >= p.Tries {
					no.Add(1)
					break
				}
				again.Add(1)
				mu.Lock()
				r.Why[why]++
				mu.Unlock()
				time.Sleep(time.Duration((0.5 + rand.Float64()) * float64(200*time.Millisecond<<min(try, 4))))
			}
			waits[i] = float64(time.Since(at).Microseconds()) / 1000
		})
	}
	wg.Wait()
	offered := time.Since(begin)
	r.Accepted, r.Rejected, r.AskedAgain = yes.Load(), no.Load(), again.Load()
	r.AcceptedRate = float64(int(float64(r.Accepted)/offered.Seconds()*10)) / 10
	slices.Sort(waits)
	r.P50, r.P99, r.Max = waits[total/2], waits[total*99/100], waits[total-1]
	r.Latency = map[string]any{"p50": r.P50, "p99": r.P99, "max": r.Max}

	var names []string
	for d := range accepted {
		if accepted[d].Load() {
			names = append(names, name(d))
		}
	}
	r.Debts = len(names)
	rows := map[string]store.Row{}
	for open := names; ; {
		var left []string
		for part := range slices.Chunk(open, 1000) {
			var got []store.Row
			if err := p.post(ctx, hc, "/v1/lookup", map[string]any{"namespace": p.Run, "debts": part}, &got); err == nil {
				for _, row := range got {
					rows[row.Debt] = row
				}
			}
			for _, n := range part {
				if row, ok := rows[n]; !ok || row.State == store.Sending {
					left = append(left, n)
				}
			}
		}
		open = left
		if len(open) == 0 || time.Since(begin) > offered+p.Drain {
			break
		}
		select {
		case <-ctx.Done():
			return r, ctx.Err()
		case <-time.After(300 * time.Millisecond):
		}
	}
	r.DrainSeconds = time.Since(begin).Seconds()
	r.SettledRate = float64(r.Debts) / r.DrainSeconds
	return r, r.audit(ctx, p, hc, names, rows)
}

// audit trusts only the provider's ledger about what was paid.
func (r *Report) audit(ctx context.Context, p Plan, hc *http.Client, names []string, rows map[string]store.Row) error {
	req, _ := http.NewRequestWithContext(ctx, http.MethodGet, p.Provider+"/ledger?namespace="+url.QueryEscape(p.Run), nil)
	resp, err := hc.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	ledger := map[string][]provider.Payment{}
	if err := json.NewDecoder(resp.Body).Decode(&ledger); err != nil {
		return err
	}
	for _, paid := range ledger {
		if len(paid) > 1 {
			r.PaidTwice++
		}
	}
	r.States = map[string]int{}
	for _, n := range names {
		row, known := rows[n]
		paid := ledger[n]
		if !known {
			r.Missing++
			continue
		}
		r.States[row.State]++
		switch {
		case row.State == store.Sending:
			r.NotFinal++
		case row.State == store.Settled && len(paid) == 0:
			r.FalseClaims++
		case row.State == store.Refused && len(paid) > 0:
			r.WronglyDenied++
		}
		if len(paid) > 0 && !bytes.Equal(paid[0].Terms, row.Terms) {
			r.WrongTerms++
		}
	}
	r.Passed = r.Debts > 0 && r.PaidTwice+r.Missing+r.NotFinal+r.FalseClaims+r.WrongTerms+r.WronglyDenied == 0
	return nil
}

func name(d int) string { return fmt.Sprintf("refund:%07d", d) }

// ask returns "" if the request was accepted, or else why not.
func (p Plan) ask(ctx context.Context, hc *http.Client, body []byte) string {
	req, _ := http.NewRequestWithContext(ctx, http.MethodPost, p.API+"/v1/debts", bytes.NewReader(body))
	req.Header.Set("Authorization", "Bearer "+p.Token)
	resp, err := hc.Do(req)
	if ne, ok := err.(net.Error); ok && ne.Timeout() {
		return "no answer in time"
	}
	if err != nil {
		return "connection broke"
	}
	defer resp.Body.Close()
	answer, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
	if resp.StatusCode < 300 || resp.StatusCode == http.StatusConflict {
		return ""
	}
	return fmt.Sprintf("%d %s", resp.StatusCode, bytes.TrimSpace(answer))
}

func (p Plan) post(ctx context.Context, hc *http.Client, path string, in, out any) error {
	body, _ := json.Marshal(in)
	req, _ := http.NewRequestWithContext(ctx, http.MethodPost, p.API+path, bytes.NewReader(body))
	req.Header.Set("Authorization", "Bearer "+p.Token)
	resp, err := hc.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("%s answered %d", path, resp.StatusCode)
	}
	return json.NewDecoder(resp.Body).Decode(out)
}
