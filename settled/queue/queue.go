// Package queue holds requests in Kafka until a worker is free. Kafka may deliver twice; that is expected and harmless here.
package queue

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"sync"
	"sync/atomic"
	"time"

	"github.com/twmb/franz-go/pkg/kadm"
	"github.com/twmb/franz-go/pkg/kerr"
	"github.com/twmb/franz-go/pkg/kgo"

	"github.com/DarshaK1Just/Agentfabric/settled/debt"
	"github.com/DarshaK1Just/Agentfabric/settled/store"
)

const Rejected = "settle.rejected" // messages nobody can read, kept for a person

// Every cell has its own topic and readers, so a cell whose database is down holds up nobody else.
func Topic(cell int) string { return fmt.Sprintf("settle.requests.%d", cell) }
func Group(cell int) string { return fmt.Sprintf("settle-workers-%d", cell) }

// Create makes the topics if they are missing.
func Create(ctx context.Context, brokers []string, cells int, partitions int32, replicas int16) error {
	cl, err := kgo.NewClient(kgo.SeedBrokers(brokers...))
	if err != nil {
		return err
	}
	defer cl.Close()
	// A message counts as accepted only once enough copies exist to survive losing one broker.
	inSync := "1"
	if replicas >= 3 {
		inSync = "2"
	}
	topics := []string{Rejected}
	for i := range cells {
		topics = append(topics, Topic(i))
	}
	res, err := kadm.NewClient(cl).CreateTopics(ctx, partitions, replicas, map[string]*string{"min.insync.replicas": &inSync}, topics...)
	if err != nil {
		return err
	}
	for _, r := range res {
		if r.Err != nil && !errors.Is(r.Err, kerr.TopicAlreadyExists) {
			return r.Err
		}
	}
	return nil
}

type Producer struct {
	cl    *kgo.Client
	cells int
	warm  atomic.Bool
}

func NewProducer(brokers []string, cells int) (*Producer, error) {
	cl, err := kgo.NewClient(kgo.SeedBrokers(brokers...),
		kgo.RequiredAcks(kgo.AllISRAcks()), kgo.ProducerLinger(2*time.Millisecond), kgo.MaxBufferedRecords(200_000), kgo.ProducerBatchCompression(kgo.Lz4Compression()),
		kgo.RecordDeliveryTimeout(10*time.Second))
	return &Producer{cl: cl, cells: cells}, err
}

func (p *Producer) Close() { p.cl.Close() }

// Ready reports whether requests can be accepted without delay.
func (p *Producer) Ready(ctx context.Context) error {
	if !p.warm.Load() {
		return errors.New("still connecting to Kafka")
	}
	return p.cl.Ping(ctx)
}

// Warm opens every connection before the first caller needs it, by sending empty messages that workers skip.
func (p *Producer) Warm(ctx context.Context) {
	for wait := 100 * time.Millisecond; ctx.Err() == nil; wait = min(2*wait, 3*time.Second) {
		var recs []*kgo.Record
		for cell := range p.cells {
			for i := range 64 { // enough different keys to reach every broker
				recs = append(recs, &kgo.Record{Topic: Topic(cell), Key: fmt.Append(nil, "warm-", i)})
			}
		}
		if p.cl.ProduceSync(ctx, recs...).FirstErr() == nil {
			p.warm.Store(true)
			return
		}
		select {
		case <-ctx.Done():
		case <-time.After(wait):
		}
	}
}

// Publish returns, for each request, nil only once it is safely stored. After an error it may or may not be; asking again is safe.
func (p *Producer) Publish(ctx context.Context, reqs []debt.Request) []error {
	errs := make([]error, len(reqs))
	var wg sync.WaitGroup
	for i, r := range reqs {
		value, err := json.Marshal(r)
		if err != nil {
			errs[i] = err
			continue
		}
		wg.Add(1)
		key := r.Key()
		p.cl.Produce(ctx, &kgo.Record{Topic: Topic(store.Number(key, p.cells)), Key: []byte(key), Value: value}, func(_ *kgo.Record, err error) {
			errs[i] = err
			wg.Done()
		})
	}
	wg.Wait()
	return errs
}

// Consume hands batches to handle and marks them read only after handle succeeds, so a crash means a repeat, never a loss.
func Consume(ctx context.Context, brokers []string, cell, cells, batch int, handle func(context.Context, []debt.Request) error) error {
	cl, err := kgo.NewClient(kgo.SeedBrokers(brokers...), kgo.ConsumerGroup(Group(cell)), kgo.ConsumeTopics(Topic(cell)),
		kgo.AutoCommitMarks(), kgo.AutoCommitInterval(time.Second), kgo.BlockRebalanceOnPoll(), kgo.ConsumeResetOffset(kgo.NewOffset().AtStart()),
		kgo.SessionTimeout(15*time.Second), kgo.RebalanceTimeout(45*time.Second), kgo.FetchMaxWait(100*time.Millisecond),
		kgo.FetchMaxPartitionBytes(4<<20))
	if err != nil {
		return err
	}
	defer func() {
		end, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if err := cl.CommitMarkedOffsets(end); err != nil {
			slog.Warn("could not save the reading position; some requests will be repeated", "error", err)
		}
		cl.CloseAllowingRebalance()
	}()
	for {
		fetches := cl.PollRecords(ctx, batch)
		if ctx.Err() != nil {
			return nil
		}
		fetches.EachError(func(t string, p int32, err error) {
			slog.Warn("cannot read from Kafka", "topic", t, "partition", p, "error", err)
		})
		records := fetches.Records()
		var reqs []debt.Request
		var elsewhere []*kgo.Record
		for _, rec := range records {
			if len(rec.Value) == 0 {
				continue // from Warm
			}
			var r debt.Request
			if json.Unmarshal(rec.Value, &r) != nil || r.Check() != nil {
				elsewhere = append(elsewhere, &kgo.Record{Topic: Rejected, Key: rec.Key, Value: rec.Value})
				continue
			}
			// Sent by an API set up for another number of cells. In this database the debt would look new and could be paid again.
			if right := store.Number(r.Key(), cells); right != cell {
				slog.Error("a request arrived at the wrong cell; check that every process has the same cells", "cell", cell, "belongs to", right)
				elsewhere = append(elsewhere, &kgo.Record{Topic: Topic(right), Key: rec.Key, Value: rec.Value})
				continue
			}
			reqs = append(reqs, r)
		}
		if len(records) > 0 {
			err := cl.ProduceSync(ctx, elsewhere...).FirstErr()
			for wait := 100 * time.Millisecond; err == nil; wait = min(2*wait, 3*time.Second) {
				if err = handle(ctx, reqs); err == nil {
					break
				}
				slog.Warn("batch failed; will try again", "requests", len(reqs), "error", err)
				select {
				case <-ctx.Done():
				case <-time.After(wait):
					err = nil
				}
			}
			if err == nil {
				cl.MarkCommitRecords(records...) // saved within a second; a crash before that means a harmless repeat
			} else if ctx.Err() == nil {
				return err // could not pass a message on: restart rather than skip it
			}
		}
		cl.AllowRebalance()
	}
}
