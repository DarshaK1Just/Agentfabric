// Package queue holds requests in Kafka until a worker is free. Kafka may deliver twice; that is expected and harmless here.
package queue

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"time"

	"github.com/twmb/franz-go/pkg/kadm"
	"github.com/twmb/franz-go/pkg/kerr"
	"github.com/twmb/franz-go/pkg/kgo"

	"github.com/DarshaK1Just/Agentfabric/settled/debt"
)

const (
	Topic    = "settle.requests"
	Rejected = "settle.rejected" // messages nobody can read, kept for a person
	Group    = "settle-workers"
)

// Create makes the topics if they are missing.
func Create(ctx context.Context, brokers []string, partitions int32, replicas int16) error {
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
	res, err := kadm.NewClient(cl).CreateTopics(ctx, partitions, replicas, map[string]*string{"min.insync.replicas": &inSync}, Topic, Rejected)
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

type Producer struct{ cl *kgo.Client }

func NewProducer(brokers []string) (*Producer, error) {
	cl, err := kgo.NewClient(kgo.SeedBrokers(brokers...), kgo.DefaultProduceTopic(Topic),
		kgo.RequiredAcks(kgo.AllISRAcks()), kgo.ProducerLinger(5*time.Millisecond), kgo.ProducerBatchCompression(kgo.Lz4Compression()),
		kgo.RecordDeliveryTimeout(10*time.Second))
	return &Producer{cl}, err
}

func (p *Producer) Close()                         { p.cl.Close() }
func (p *Producer) Ping(ctx context.Context) error { return p.cl.Ping(ctx) }

// Publish returns nil only once the request is safely stored. After an error it may or may not be; asking again is safe.
func (p *Producer) Publish(ctx context.Context, r debt.Request) error {
	value, err := json.Marshal(r)
	if err != nil {
		return err
	}
	return p.cl.ProduceSync(ctx, &kgo.Record{Key: []byte(r.Key()), Value: value}).FirstErr()
}

// Consume hands batches to handle and marks them read only after handle succeeds, so a crash means a repeat, never a loss.
func Consume(ctx context.Context, brokers []string, batch int, handle func(context.Context, []debt.Request) error) error {
	cl, err := kgo.NewClient(kgo.SeedBrokers(brokers...), kgo.ConsumerGroup(Group), kgo.ConsumeTopics(Topic),
		kgo.DisableAutoCommit(), kgo.BlockRebalanceOnPoll(), kgo.ConsumeResetOffset(kgo.NewOffset().AtStart()),
		kgo.SessionTimeout(15*time.Second), kgo.RebalanceTimeout(45*time.Second), kgo.FetchMaxWait(200*time.Millisecond))
	if err != nil {
		return err
	}
	defer cl.CloseAllowingRebalance()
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
		var unreadable []*kgo.Record
		for _, rec := range records {
			var r debt.Request
			if json.Unmarshal(rec.Value, &r) != nil || r.Check() != nil {
				unreadable = append(unreadable, &kgo.Record{Topic: Rejected, Key: rec.Key, Value: rec.Value})
				continue
			}
			reqs = append(reqs, r)
		}
		if len(records) > 0 {
			err := cl.ProduceSync(ctx, unreadable...).FirstErr()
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
				commit, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
				if err := cl.CommitRecords(commit, records...); err != nil {
					slog.Warn("could not mark a batch as read; it will be repeated", "error", err)
				}
				cancel()
			} else if ctx.Err() == nil {
				return err // could not keep an unreadable message: restart rather than skip it
			}
		}
		cl.AllowRebalance()
	}
}
