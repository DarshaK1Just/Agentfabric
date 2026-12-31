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

// DSN is the address of this test's own tables.
func DSN(t *testing.T) string {
	t.Helper()
	dsn := os.Getenv("SETTLED_TEST_DATABASE_URL")
	if dsn == "" {
		if os.Getenv("SETTLED_REQUIRE_FULL") != "" {
			t.Fatal("SETTLED_TEST_DATABASE_URL is required")
		}
		t.Skip("set SETTLED_TEST_DATABASE_URL to a throwaway PostgreSQL")
	}
	u, err := url.Parse(dsn)
	if err != nil {
		t.Fatal(err)
	}
	q := u.Query()
	q.Set("search_path", schema(t))
	u.RawQuery = q.Encode()
	return u.String()
}

func schema(t *testing.T) string {
	return fmt.Sprintf("t%x", sha256.Sum256(fmt.Appendf(nil, "%d %s", os.Getpid(), t.Name())))[:24]
}

// Open returns a store. Calls from the same test share its tables; other tests never see them, or sweep them.
func Open(t *testing.T) *store.Store {
	t.Helper()
	ctx, dsn := context.Background(), DSN(t)
	run := func(sql string) error {
		conn, err := pgx.Connect(ctx, dsn)
		if err != nil {
			return err
		}
		defer conn.Close(ctx)
		_, err = conn.Exec(ctx, sql)
		return err
	}
	if err := run("CREATE SCHEMA IF NOT EXISTS " + schema(t)); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { run("SET client_min_messages=error; DROP SCHEMA IF EXISTS " + schema(t) + " CASCADE") })
	s, err := store.Open(ctx, dsn, 12)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(s.Close)
	if err := s.Migrate(ctx); err != nil {
		t.Fatal(err)
	}
	return s
}
