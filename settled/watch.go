package main

import (
	"context"
	"strconv"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promauto"

	"github.com/DarshaK1Just/Agentfabric/settled/store"
)

var (
	lagging = promauto.NewGaugeVec(prometheus.GaugeOpts{Name: "settled_consumer_lag", Help: "Requests in Kafka not yet read by a worker."}, []string{"cell"})
	unsure  = promauto.NewGaugeVec(prometheus.GaugeOpts{Name: "settled_unsure_debts", Help: "Debts waiting for a person."}, []string{"cell"})
)

// watch measures what no single process can count for itself. It runs in the API, which is there when no worker is. Every copy
// reports the same numbers, so take the largest, not the sum. A number that cannot be read is removed rather than left stale.
func watch(ctx context.Context, cells store.Cells, lag func(context.Context) ([]int64, error)) {
	every := time.NewTicker(5 * time.Second)
	defer every.Stop()
	for {
		for i, cell := range cells {
			check, cancel := context.WithTimeout(ctx, 2*time.Second)
			n, err := cell.Unsure(check)
			cancel()
			set(unsure, i, n, err)
		}
		if lag != nil {
			check, cancel := context.WithTimeout(ctx, 4*time.Second)
			behind, err := lag(check)
			cancel()
			if err != nil {
				lagging.Reset()
			}
			for i, n := range behind {
				set(lagging, i, n, nil)
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-every.C:
		}
	}
}

func set(g *prometheus.GaugeVec, cell int, n int64, err error) {
	if err != nil {
		g.DeleteLabelValues(strconv.Itoa(cell))
		return
	}
	g.WithLabelValues(strconv.Itoa(cell)).Set(float64(n))
}
