// Package storetest gives each test its own empty tables.
package storetest

import (
	"context"
	"crypto/sha256"
	"fmt"
	"net/url"
	"os"
	"testing"

	"github.com/jackc/pgx/v5"

	"github.com/DarshaK1Just/Agentfabric/settled/store"
)

// Open returns a store. Calls from the same test share its tables; other tests never see them, or sweep them.
func Open(t *testing.T) *store.Store {
	t.Helper()
	dsn := os.Getenv("SETTLED_TEST_DATABASE_URL")
	if dsn == "" {
		if os.Getenv("SETTLED_REQUIRE_FULL") != "" {
			t.Fatal("SETTLED_TEST_DATABASE_URL is required")
		}
		t.Skip("set SETTLED_TEST_DATABASE_URL to a throwaway PostgreSQL")
	}
	ctx := context.Background()
	schema := fmt.Sprintf("t%x", sha256.Sum256(fmt.Appendf(nil, "%d %s", os.Getpid(), t.Name())))[:24]
	conn, err := pgx.Connect(ctx, dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close(ctx)
	if _, err := conn.Exec(ctx, "CREATE SCHEMA IF NOT EXISTS "+schema); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if conn, err := pgx.Connect(ctx, dsn); err == nil {
			conn.Exec(ctx, "SET client_min_messages=error; DROP SCHEMA IF EXISTS "+schema+" CASCADE")
			conn.Close(ctx)
		}
	})
	u, err := url.Parse(dsn)
	if err != nil {
		t.Fatal(err)
	}
	q := u.Query()
	q.Set("search_path", schema)
	u.RawQuery = q.Encode()
	s, err := store.Open(ctx, u.String(), 12)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(s.Close)
	if err := s.Migrate(ctx); err != nil {
		t.Fatal(err)
	}
	return s
}
