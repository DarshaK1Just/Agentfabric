// Package provider talks to whoever moves the money. A missing or unclear reply is never read as "it did not happen".
package provider

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promauto"

	"github.com/DarshaK1Just/Agentfabric/settled/store"
)

var (
	// ErrLost: no trustworthy reply. The payment may or may not have happened.
	ErrLost = errors.New("no trustworthy reply")
	// ErrRefused: the provider certainly did nothing.
	ErrRefused = errors.New("refused")
)

type Client struct {
	url  string
	http *http.Client
}

type payment struct {
	Namespace string          `json:"namespace"`
	Debt      string          `json:"debt"`
	Terms     json.RawMessage `json:"terms"`
}

func New(url string, timeout time.Duration, conns int) *Client {
	return &Client{url, &http.Client{
		Timeout:       timeout,
		Transport:     &http.Transport{MaxIdleConns: conns, MaxIdleConnsPerHost: conns, IdleConnTimeout: 30 * time.Second},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}}
}

var took = promauto.NewHistogramVec(prometheus.HistogramOpts{Name: "settled_provider_seconds", Help: "Time one call to the provider took, by what came back.",
	Buckets: prometheus.ExponentialBuckets(0.005, 2, 12)}, []string{"result"})

// Send makes exactly one attempt and returns the provider's record.
func (c *Client) Send(ctx context.Context, j store.Job) (record json.RawMessage, err error) {
	defer func(begin time.Time) {
		result := "ok"
		switch {
		case errors.Is(err, ErrRefused):
			result = "refused"
		case err != nil:
			result = "lost"
		}
		took.WithLabelValues(result).Observe(time.Since(begin).Seconds())
	}(time.Now())
	body, err := json.Marshal(payment{j.Namespace, j.Debt, j.Terms})
	if err != nil {
		return nil, fmt.Errorf("%w: %v", ErrRefused, err)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.url+"/pay", bytes.NewReader(body))
	if err != nil {
		return nil, fmt.Errorf("%w: %v", ErrRefused, err)
	}
	// Go's HTTP client silently repeats a request that carries an Idempotency-Key when a reused connection drops, because it
	// assumes the server honours the key. A provider that ignores keys would then pay twice from one Send. Without GetBody
	// it cannot repeat a request it has begun to write, so repeating stays our decision. TestSendsOnce guards this.
	req.GetBody = nil
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Idempotency-Key", j.Key)
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, ErrLost
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
	switch {
	case err != nil:
		return nil, ErrLost
	case resp.StatusCode == http.StatusOK && json.Valid(data):
		return data, nil
	case resp.StatusCode == http.StatusUnprocessableEntity:
		return nil, ErrRefused
	}
	return nil, ErrLost
}
