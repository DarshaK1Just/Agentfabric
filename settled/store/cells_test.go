package store_test

import (
	"context"
	"errors"
	"fmt"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"

	"github.com/DarshaK1Just/Agentfabric/settled/debt"
	"github.com/DarshaK1Just/Agentfabric/settled/store"
	"github.com/DarshaK1Just/Agentfabric/settled/storetest"
)

// If this fails, existing debts would be looked for in the wrong database and paid again. Never change the expected values.
func TestCellNumbersNeverChange(t *testing.T) {
	for name, want := range map[string][3]int{"refund:A17": {0, 1, 1}, "refund:A18": {0, 0, 2}} {
		key := debt.Key("default", name)
		if got := [3]int{store.Number(key, 1), store.Number(key, 2), store.Number(key, 4)}; got != want {
			t.Errorf("%s: %v, want %v", name, got, want)
		}
	}
}

func TestWrongDatabaseIsRefused(t *testing.T) {
	storetest.Open(t) // sets this test's tables up as cell 0 of 1
	ctx := context.Background()
	dsn := storetest.DSN(t)
	cells, err := store.OpenCells(ctx, []string{dsn, dsn}, 2)
	if err != nil {
		t.Fatal(err)
	}
	defer cells.Close()
	for i, c := range cells {
		if err := c.Verify(ctx); !errors.Is(err, store.ErrWrongCell) {
			t.Errorf("cell %d: %v", i, err)
		}
		if err := c.Migrate(ctx); !errors.Is(err, store.ErrWrongCell) {
			t.Errorf("migrating cell %d: %v", i, err)
		}
	}
}

// PostgreSQL plans a query while the table is nearly empty and keeps that plan. Reading the whole table to find a few debts is
// invisible in small tests and halves the speed in real use.
func TestDebtsAreFoundByIndex(t *testing.T) {
	db := storetest.Open(t)
	ctx := context.Background()
	for round := range 12 { // enough repeats for PostgreSQL to settle on one plan
		reqs := make([]debt.Request, 200)
		for i := range reqs {
			reqs[i] = debt.Request{Namespace: "n", Debt: fmt.Sprint(round, "-", i), Terms: []byte(`{}`)}
		}
		jobs, err := db.Claim(ctx, reqs, time.Minute)
		if err != nil || len(jobs) != 200 {
			t.Fatal(len(jobs), err)
		}
		results := make([]store.Result, len(jobs))
		for i, j := range jobs {
			results[i] = store.Result{Job: j, State: store.Settled, Record: []byte(`{}`)}
		}
		if done, err := db.Finish(ctx, results); err != nil || len(done) != 200 {
			t.Fatal(len(done), err)
		}
	}
	db.Close() // a connection reports its counts when it closes
	conn, err := pgx.Connect(ctx, storetest.DSN(t))
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close(ctx)
	var byIndex, read int64
	for end := time.Now().Add(5 * time.Second); byIndex < 2400 && time.Now().Before(end); time.Sleep(50 * time.Millisecond) {
		if err := conn.QueryRow(ctx, "SELECT idx_scan, seq_tup_read FROM pg_stat_user_tables WHERE relid='debts'::regclass").Scan(&byIndex, &read); err != nil {
			t.Fatal(err)
		}
	}
	if byIndex < 2400 || read > 0 {
		t.Errorf("%d index lookups, but %d rows read by going through the whole table", byIndex, read)
	}
}
