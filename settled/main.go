// Command settled pays each debt once, however many agents ask and whatever crashes.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/pprof"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"github.com/prometheus/client_golang/prometheus/promhttp"

	"github.com/DarshaK1Just/Agentfabric/settled/api"
	"github.com/DarshaK1Just/Agentfabric/settled/cache"
	"github.com/DarshaK1Just/Agentfabric/settled/debt"
	"github.com/DarshaK1Just/Agentfabric/settled/load"
	"github.com/DarshaK1Just/Agentfabric/settled/provider"
	"github.com/DarshaK1Just/Agentfabric/settled/queue"
	"github.com/DarshaK1Just/Agentfabric/settled/settler"
	"github.com/DarshaK1Just/Agentfabric/settled/store"
	"github.com/DarshaK1Just/Agentfabric/settled/telemetry"
)

const usage = `settled migrate | api | worker | fake-provider | load   (each takes -h)

Secrets come from the environment: SETTLED_TOKEN, and SETTLED_DATABASE_URL with one address per cell, separated by spaces.
Never change the number or order of the cells.`

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	commands := map[string]func(context.Context, []string) error{
		"migrate": migrate, "api": serve, "worker": worker, "fake-provider": fake, "load": runLoad}
	if len(os.Args) < 2 || commands[os.Args[1]] == nil {
		fmt.Fprintln(os.Stderr, usage)
		os.Exit(2)
	}
	if err := commands[os.Args[1]](ctx, os.Args[2:]); err != nil {
		slog.Error(os.Args[1]+" stopped", "error", err)
		os.Exit(1)
	}
}

type common struct {
	fs                              *flag.FlagSet
	brokers, provider, listen, ops  *string
	redis                           *string
	dedupes                         *bool
	parallel, conns, room           *int
	lease, sendTimeout, drainNotice *time.Duration
}

func options(name string) common {
	fs := flag.NewFlagSet(name, flag.ExitOnError)
	return common{fs,
		fs.String("kafka", "", "Kafka brokers, comma separated; without it the API settles while the caller waits"),
		fs.String("provider", "http://localhost:8090", "payment provider"),
		fs.String("listen", ":8080", "address for callers"),
		fs.String("ops", ":9090", "address for health checks and metrics"),
		fs.String("redis", "", "Redis address for remembering final answers; optional"),
		fs.Bool("provider-honours-keys", false, "set only if the provider really does, for at least a day; use the same value for every process on one database"),
		fs.Int("parallel", 1024, "payments in flight in this process, for each cell"),
		fs.Int("db-connections", 16, "connections to each database"),
		fs.Int("room", 2000, "requests served at once before callers are told to come back"),
		fs.Duration("lease", 30*time.Second, "how long a sender may stay quiet"),
		fs.Duration("send-timeout", 3*time.Second, "how long to wait for the provider"),
		fs.Duration("drain-notice", 0, "how long to keep answering after being told to stop"),
	}
}

func open(ctx context.Context, conns int) (store.Cells, error) {
	dsns := strings.Fields(os.Getenv("SETTLED_DATABASE_URL"))
	if len(dsns) == 0 {
		return nil, errors.New("set SETTLED_DATABASE_URL")
	}
	return store.OpenCells(ctx, dsns, int32(conns))
}

// verify waits for a database to answer and stops if it is the wrong one.
func verify(ctx context.Context, s *store.Store) error {
	for wait := 100 * time.Millisecond; ; wait = min(2*wait, 3*time.Second) {
		err := s.Verify(ctx)
		if err == nil || errors.Is(err, store.ErrWrongCell) {
			return err
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(wait):
		}
	}
}

func (c common) cache() (*cache.Cache, error) {
	if *c.redis == "" {
		return nil, nil
	}
	return cache.Open(*c.redis)
}

func (c common) settler(s *store.Store) *settler.Settler {
	st := settler.New(s, provider.New(*c.provider, *c.sendTimeout, *c.parallel), *c.dedupes, *c.parallel)
	st.Lease = *c.lease
	return st
}

func migrate(ctx context.Context, args []string) error {
	c := options("migrate")
	partitions := c.fs.Int("partitions", 24, "Kafka partitions: the most workers that can share a cell")
	replicas := c.fs.Int("replicas", 1, "copies Kafka keeps of each message")
	c.fs.Parse(args)
	s, err := open(ctx, 2)
	if err != nil {
		return err
	}
	defer s.Close()
	return retry(ctx, 2*time.Minute, func() error {
		for _, cell := range s {
			if err := cell.Migrate(ctx); err != nil {
				return err
			}
		}
		if *c.brokers == "" {
			return nil
		}
		return queue.Create(ctx, strings.Split(*c.brokers, ","), len(s), int32(*partitions), int16(*replicas))
	})
}

func serve(ctx context.Context, args []string) error {
	c := options("api")
	c.fs.Parse(args)
	flush, err := telemetry.Start(ctx, "settled-api")
	if err != nil {
		return err
	}
	defer flush()
	token := os.Getenv("SETTLED_TOKEN")
	if len(token) < 16 {
		return errors.New("set SETTLED_TOKEN to at least 16 characters")
	}
	s, err := open(ctx, *c.conns)
	if err != nil {
		return err
	}
	defer s.Close()
	remembered, err := c.cache()
	if err != nil {
		return err
	}
	defer remembered.Close()
	srv := &api.Server{Store: s, Cache: remembered, Token: token, Room: make(chan struct{}, *c.room)}
	ready := s.Ready
	if *c.brokers != "" {
		p, err := queue.NewProducer(strings.Split(*c.brokers, ","), len(s))
		if err != nil {
			return err
		}
		defer p.Close()
		go p.Warm(ctx)
		srv.Publish, ready = p.Publish, p.Ready // it can accept work while the databases are away
		go watch(ctx, s, p.Lag)
	} else {
		cells := make([]*settler.Settler, len(s))
		for i, cell := range s {
			if err := verify(ctx, cell); err != nil {
				return err
			}
			cells[i] = c.settler(cell)
			cells[i].Learned = remembered.Learned
			go cells[i].Sweep(ctx)
		}
		go watch(ctx, s, nil)
		srv.Settle = func(ctx context.Context, r debt.Request) error {
			return cells[store.Number(r.Key(), len(s))].Settle(ctx, []debt.Request{r})
		}
	}
	return c.listenUntilDone(ctx, srv.Handler(), ready)
}

func worker(ctx context.Context, args []string) error {
	c := options("worker")
	batch := c.fs.Int("batch", 4000, "requests claimed together")
	c.fs.Parse(args)
	if *c.brokers == "" {
		return errors.New("a worker needs -kafka")
	}
	flush, err := telemetry.Start(ctx, "settled-worker")
	if err != nil {
		return err
	}
	defer flush()
	s, err := open(ctx, *c.conns)
	if err != nil {
		return err
	}
	defer s.Close()
	remembered, err := c.cache()
	if err != nil {
		return err
	}
	defer remembered.Close()
	ctx, stop := context.WithCancel(ctx)
	defer stop()
	go c.listenUntilDone(ctx, nil, func(context.Context) error { return nil }) // one cell being away is no reason to stop the others
	ended := make(chan error, len(s))
	for i, cell := range s {
		go func() { ended <- c.work(ctx, i, len(s), *batch, cell, remembered) }()
	}
	for range s {
		if e := <-ended; e != nil && err == nil {
			err = e
			stop() // let the others finish, then restart
		}
	}
	return err
}

// work serves one cell until ctx ends, then finishes what it has begun.
func (c common) work(ctx context.Context, number, cells, batch int, cell *store.Store, remembered *cache.Cache) error {
	if err := verify(ctx, cell); err != nil {
		if ctx.Err() != nil {
			return nil
		}
		return err
	}
	st := c.settler(cell)
	st.Learned = remembered.Learned
	ctx, stop := context.WithCancel(ctx)
	swept := make(chan struct{})
	go func() { defer close(swept); st.Sweep(ctx) }()
	err := queue.Consume(ctx, strings.Split(*c.brokers, ","), number, cells, batch, st.Take)
	stop()
	<-swept
	st.Close()
	return err
}

func fake(ctx context.Context, args []string) error {
	c := options("fake-provider")
	f := &provider.Fake{}
	c.fs.BoolVar(&f.HonoursKeys, "honours-keys", true, "remember idempotency keys")
	c.fs.DurationVar(&f.Latency, "latency", 20*time.Millisecond, "typical time to pay")
	c.fs.Float64Var(&f.LoseReply, "lose", 0.02, "share of payments made whose reply is lost")
	c.fs.Float64Var(&f.FailBefore, "fail", 0.02, "share of requests that fail before paying")
	c.fs.Parse(args)
	return c.listenUntilDone(ctx, f.Handler(), func(context.Context) error { return nil })
}

func runLoad(ctx context.Context, args []string) error {
	fs := flag.NewFlagSet("load", flag.ExitOnError)
	p := load.Plan{Token: os.Getenv("SETTLED_TOKEN")}
	fs.StringVar(&p.API, "api", "http://localhost:8080", "one or more addresses, comma separated")
	fs.StringVar(&p.Provider, "provider", "http://localhost:8090", "")
	fs.StringVar(&p.Run, "run", fmt.Sprintf("load-%d", time.Now().Unix()), "name of this run")
	fs.IntVar(&p.Rate, "rate", 500, "requests a second")
	fs.DurationVar(&p.For, "for", 15*time.Second, "how long to ask")
	fs.IntVar(&p.Copies, "copies", 3, "agents asking for each debt")
	fs.Float64Var(&p.Conflicts, "conflicts", 0.01, "share of debts also asked for on other terms")
	fs.DurationVar(&p.Drain, "drain", time.Minute, "how long to wait for final answers")
	fs.IntVar(&p.Batch, "batch", 1, "debts asked for in one call")
	fs.Float64Var(&p.Repeats, "repeats", 0, "share of requests that ask again for a debt from at least 3 seconds ago")
	fs.IntVar(&p.Tries, "tries", 1, "how often an agent asks before giving up")
	fs.Parse(args)
	r, err := load.Run(ctx, p)
	if err != nil {
		return err
	}
	out, _ := json.Marshal(r)
	fmt.Println(string(out))
	if !r.Passed {
		return errors.New("the audit found a problem")
	}
	return nil
}

// listenUntilDone serves callers and, on a second address, health checks and metrics. It lets requests in progress finish.
func (c common) listenUntilDone(ctx context.Context, h http.Handler, ready func(context.Context) error) error {
	ops := http.NewServeMux()
	ops.Handle("GET /metrics", promhttp.Handler())
	ops.HandleFunc("GET /debug/pprof/", pprof.Index)
	ops.HandleFunc("GET /debug/pprof/profile", pprof.Profile)
	ops.HandleFunc("GET /livez", func(w http.ResponseWriter, _ *http.Request) { fmt.Fprintln(w, "ok") })
	ops.HandleFunc("GET /readyz", func(w http.ResponseWriter, r *http.Request) {
		check, cancel := context.WithTimeout(r.Context(), 2*time.Second)
		defer cancel()
		if ctx.Err() != nil || ready(check) != nil {
			http.Error(w, "not ready", http.StatusServiceUnavailable)
			return
		}
		fmt.Fprintln(w, "ok")
	})
	failed := make(chan error, 2)
	servers := []*http.Server{{Addr: *c.ops, Handler: ops, ReadHeaderTimeout: 5 * time.Second}}
	if h != nil {
		servers = append(servers, &http.Server{Addr: *c.listen, Handler: h, ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 15 * time.Second, IdleTimeout: 60 * time.Second})
	}
	for _, s := range servers {
		go func() { failed <- s.ListenAndServe() }()
	}
	select {
	case err := <-failed:
		return err
	case <-ctx.Done():
	}
	time.Sleep(*c.drainNotice)
	end, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	for _, s := range servers {
		s.Shutdown(end)
	}
	return nil
}

func retry(ctx context.Context, limit time.Duration, f func() error) error {
	for end := time.Now().Add(limit); ; {
		err := f()
		if err == nil || time.Now().After(end) || ctx.Err() != nil {
			return err
		}
		time.Sleep(time.Second)
	}
}
