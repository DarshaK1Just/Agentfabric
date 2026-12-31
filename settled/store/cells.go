package store

import (
	"context"
	"strconv"
	"sync"
	"time"

	"github.com/DarshaK1Just/Agentfabric/settled/debt"
)

// Cells splits all debts over several databases by key. Each cell has its own database, queue and workers, so one that fails
// stops only its own share. The number of cells is fixed for life: with another number the same debt would be looked for in a
// different database. Start with more cells than servers and move whole databases to new servers as load grows.
type Cells []*Store

// OpenCells opens every database and refuses any that belongs elsewhere. A database that cannot be reached does not stop the
// others; it is checked when it returns, before its first use.
func OpenCells(ctx context.Context, dsns []string, conns int32) (Cells, error) {
	var c Cells
	for i, dsn := range dsns {
		s, err := Open(ctx, dsn, conns)
		if err != nil {
			c.Close()
			return nil, err
		}
		s.number, s.total = i, len(dsns)
		c = append(c, s)
	}
	return c, nil
}

// Verify waits until the database answers and is the right one.
func (s *Store) Verify(ctx context.Context) error { return s.check(ctx, s.db) }

func (c Cells) Close() {
	for _, s := range c {
		s.Close()
	}
}

// Number says which cell a key belongs to. It must never change.
func Number(key string, total int) int {
	n, _ := strconv.ParseUint(key[:8], 16, 32) // the first 32 bits of a SHA-256
	return int(n % uint64(total))
}

func (c Cells) Of(key string) *Store { return c[Number(key, len(c))] }

func (c Cells) Lookup(ctx context.Context, namespace string, names []string) ([]Row, error) {
	parts := make([][]string, len(c))
	for _, n := range names {
		i := Number(debt.Key(namespace, n), len(c))
		parts[i] = append(parts[i], n)
	}
	var mu sync.Mutex
	var wg sync.WaitGroup
	var all []Row
	var failed error
	for i, part := range parts {
		if len(part) == 0 {
			continue
		}
		wg.Go(func() {
			rows, err := c[i].Lookup(ctx, namespace, part)
			mu.Lock()
			defer mu.Unlock()
			all = append(all, rows...)
			if err != nil {
				failed = err
			}
		})
	}
	wg.Wait()
	return all, failed
}

// Ready reports whether every database answers.
func (c Cells) Ready(ctx context.Context) error {
	ctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	for _, s := range c {
		if err := s.Ping(ctx); err != nil {
			return err
		}
	}
	return nil
}
