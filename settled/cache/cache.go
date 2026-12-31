// Package cache remembers final answers in Redis. A final answer never changes, so it can be stale in no way that matters, and
// nothing here can permit a payment: without Redis, or with an empty one, the service is slower and otherwise the same.
package cache

import (
	"context"
	"encoding/json"
	"sync/atomic"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promauto"
	"github.com/redis/rueidis"

	"github.com/DarshaK1Just/Agentfabric/settled/store"
)

var asked = promauto.NewCounterVec(prometheus.CounterOpts{Name: "settled_cache_total", Help: "Cache lookups."}, []string{"result"})

const (
	keep     = 24 * time.Hour
	patience = 100 * time.Millisecond // slower than this and the database is the better place to ask
	rest     = 2 * time.Second        // how long to leave Redis alone after it fails
)

// Cache works as an always empty cache when nil.
type Cache struct {
	client rueidis.Client
	until  atomic.Int64 // do not ask Redis before this moment
}

func Open(addr string) (*Cache, error) {
	cl, err := rueidis.NewClient(rueidis.ClientOption{InitAddress: []string{addr}, ForceSingleClient: true, DisableCache: true,
		ConnWriteTimeout: time.Second, DisableRetry: true})
	if err != nil {
		return nil, err
	}
	return &Cache{client: cl}, nil
}

func (c *Cache) Close() {
	if c != nil {
		c.client.Close()
	}
}

func Final(state string) bool {
	return state == store.Settled || state == store.Refused || state == store.Cancelled
}

func (c *Cache) resting() bool { return c == nil || time.Now().UnixNano() < c.until.Load() }

func (c *Cache) failed() {
	asked.WithLabelValues("error").Inc()
	c.until.Store(time.Now().Add(rest).UnixNano())
}

// Get returns the known final answers. Anything else, including any trouble, is simply left out.
func (c *Cache) Get(ctx context.Context, keys []string) map[string]store.Row {
	if c.resting() || len(keys) == 0 {
		return nil
	}
	ctx, cancel := context.WithTimeout(ctx, patience)
	defer cancel()
	values, err := c.client.Do(ctx, c.client.B().Mget().Key(keys...).Build()).ToArray()
	if err != nil || len(values) != len(keys) {
		c.failed()
		return nil
	}
	found := map[string]store.Row{}
	for i, v := range values {
		text, err := v.AsBytes()
		var row store.Row
		if err != nil || json.Unmarshal(text, &row) != nil || row.Key != keys[i] || !Final(row.State) {
			continue
		}
		found[keys[i]] = row
	}
	asked.WithLabelValues("hit").Add(float64(len(found)))
	asked.WithLabelValues("miss").Add(float64(len(keys) - len(found)))
	return found
}

// Learned stores results that the database has recorded.
func (c *Cache) Learned(results []store.Result) {
	if c.resting() {
		return
	}
	var cmds rueidis.Commands
	for _, r := range results {
		if !Final(r.State) {
			continue
		}
		row := store.Row{Namespace: r.Job.Namespace, Debt: r.Job.Debt, Key: r.Job.Key, State: r.State, Terms: r.Job.Terms, Record: r.Record, Attempt: r.Job.Attempt}
		if r.State == store.Settled {
			row.Proof = "reply"
		}
		if text, err := json.Marshal(row); err == nil {
			cmds = append(cmds, c.client.B().Set().Key(row.Key).Value(rueidis.BinaryString(text)).Ex(keep).Build())
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	for _, res := range c.client.DoMulti(ctx, cmds...) {
		if res.Error() != nil {
			c.failed()
			return
		}
	}
}
