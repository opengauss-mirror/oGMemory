package cacheruntime

import (
	"bytes"
	"context"
	"errors"
	"net"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
)

func TestRedisMGetSingleKeyContract(t *testing.T) {
	s := miniredis.RunT(t)
	s.Set("binary", string([]byte{0, 1, 255}))
	s.Set("empty", "")
	s.Lpush("list", "entry")
	r, err := New(Config{Provider: "redis", CommandTimeoutMS: 500,
		Params: map[string]interface{}{"endpoints": []string{"redis://" + s.Addr()}}})
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close(context.Background())
	for _, tc := range []struct {
		key   string
		found bool
		data  []byte
	}{
		{"binary", true, []byte{0, 1, 255}}, {"empty", true, []byte{}}, {"missing", false, nil},
	} {
		got, err := r.MGet(context.Background(), []string{tc.key})
		if err != nil || len(got) != 1 || got[0].Found != tc.found || !bytes.Equal(got[0].Data, tc.data) {
			t.Fatalf("single %s: %+v, %v", tc.key, got, err)
		}
	}
	if got, err := r.MGet(context.Background(), []string{"list"}); err == nil || !strings.HasPrefix(err.Error(), "WRONGTYPE") || got != nil {
		t.Fatalf("single wrong-type: %+v, %v", got, err)
	}
}

type countingConn struct {
	net.Conn
	writes *atomic.Int64
}

func (c countingConn) Write(b []byte) (int, error) {
	c.writes.Add(1)
	return c.Conn.Write(b)
}

func TestRedisMGetUsesOneWriteAndPreservesValues(t *testing.T) {
	s := miniredis.RunT(t)
	s.Set("binary", string([]byte{0, 1, 255}))
	s.Set("empty", "")
	var writes atomic.Int64
	client := redis.NewClient(&redis.Options{
		Addr: s.Addr(), MaxRetries: -1, ContextTimeoutEnabled: true,
		Dialer: func(ctx context.Context, network, addr string) (net.Conn, error) {
			conn, err := (&net.Dialer{}).DialContext(ctx, network, addr)
			if err != nil {
				return nil, err
			}
			return countingConn{conn, &writes}, nil
		},
	})
	r, err := WithProvider(&redisProvider{client}, Config{CommandTimeoutMS: 500})
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close(context.Background())
	if err := r.Ping(context.Background()); err != nil {
		t.Fatal(err)
	}
	writes.Store(0)
	before := s.CommandCount()
	got, err := r.MGet(context.Background(), []string{"binary", "empty", "missing", "binary"})
	want := []Value{{Data: []byte{0, 1, 255}, Found: true}, {Data: []byte{}, Found: true}, {}, {Data: []byte{0, 1, 255}, Found: true}}
	if err != nil || !reflect.DeepEqual(got, want) {
		t.Fatalf("values: %+v, %v", got, err)
	}
	if n := writes.Load(); n != 1 {
		t.Fatalf("batch used %d network writes, want 1", n)
	}
	if n := s.CommandCount() - before; n != 4 {
		t.Fatalf("batch sent %d commands, want 4 GETs", n)
	}
	writes.Store(0)
	if got, err := r.MGet(context.Background(), nil); err != nil || len(got) != 0 || writes.Load() != 0 {
		t.Fatalf("empty batch: %+v, %v, writes=%d", got, err, writes.Load())
	}
}

func TestRedisMGetPreservesWrongTypeAfterMiss(t *testing.T) {
	s := miniredis.RunT(t)
	s.Set("valid", "value")
	s.Lpush("list", "entry")
	p, err := newRedis(map[string]interface{}{"endpoints": []string{"redis://" + s.Addr()}})
	if err != nil {
		t.Fatal(err)
	}
	r, err := WithProvider(p, Config{CommandTimeoutMS: 500})
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close(context.Background())
	// Native MGET silently maps wrong-type keys to misses; GET must remain an error.
	native, err := p.(*redisProvider).client.MGet(context.Background(), "missing", "list", "valid").Result()
	if err != nil || len(native) != 3 || native[0] != nil || native[1] != nil || native[2] != "value" {
		t.Fatalf("native MGET: %+v, %v", native, err)
	}
	if got, err := r.MGet(context.Background(), []string{"missing", "list", "valid"}); err == nil || !strings.HasPrefix(err.Error(), "WRONGTYPE") || got != nil {
		t.Fatalf("wrong-type batch: %+v, %v", got, err)
	}
}

type blockedBatchProvider struct {
	blockedProvider
}

func (p *blockedBatchProvider) Get(context.Context, string) (Value, error) {
	return Value{}, errors.New("sequential Get selected")
}
func (p *blockedBatchProvider) MGet(context.Context, []string) ([]Value, error) {
	close(p.started)
	<-p.release
	return []Value{{Found: true}}, nil
}

func TestMGetTimeoutRetainsSlotAndCloseWaits(t *testing.T) {
	p := &blockedBatchProvider{blockedProvider{started: make(chan struct{}), release: make(chan struct{})}}
	r, _ := WithProvider(p, Config{CommandTimeoutMS: 20, MaxInflight: 1})
	defer func() {
		close(p.release)
		if err := r.Close(context.Background()); err != nil {
			t.Error(err)
		}
		if err := r.Close(context.Background()); err != nil || p.closed.Load() != 1 {
			t.Errorf("provider close: %v, count=%d", err, p.closed.Load())
		}
	}()
	if _, err := r.MGet(context.Background(), []string{"one", "two", "one"}); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("batch deadline: %v", err)
	}
	if err := r.Ping(context.Background()); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("timed-out batch released slot: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer cancel()
	if err := r.Close(ctx); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("close: %v", err)
	}
	if p.closed.Load() != 0 {
		t.Fatal("closed provider with batch still active")
	}
}

type resultBatchProvider struct {
	blockedProvider
	values []Value
	err    error
}

func (p *resultBatchProvider) Get(context.Context, string) (Value, error) {
	return Value{}, errors.New("sequential Get selected")
}
func (p *resultBatchProvider) MGet(context.Context, []string) ([]Value, error) {
	return p.values, p.err
}

func TestMGetChecksBatchResultLengthAndPreservesError(t *testing.T) {
	backendErr := errors.New("backend unavailable")
	for _, tc := range []struct {
		name         string
		values       []Value
		err, wantErr error
	}{
		{name: "short", values: []Value{{Found: true}}, wantErr: ErrInvalidData},
		{name: "long", values: []Value{{}, {}, {}}, wantErr: ErrInvalidData},
		{name: "error", err: backendErr, wantErr: backendErr},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := &resultBatchProvider{values: tc.values, err: tc.err}
			r, _ := WithProvider(p, Config{})
			defer r.Close(context.Background())
			got, err := r.MGet(context.Background(), []string{"one", "two"})
			if !errors.Is(err, tc.wantErr) || got != nil {
				t.Fatalf("batch result: %+v, %v, want %v", got, err, tc.wantErr)
			}
		})
	}
}

type deadlineGetProvider struct {
	blockedProvider
	contexts []context.Context
}

func (p *deadlineGetProvider) Get(ctx context.Context, key string) (Value, error) {
	p.contexts = append(p.contexts, ctx)
	if key == "first" {
		return Value{Data: []byte("value"), Found: true}, nil
	}
	<-ctx.Done()
	return Value{}, ctx.Err()
}

func TestMGetSequentialFallbackSharesTotalDeadline(t *testing.T) {
	p := &deadlineGetProvider{}
	r, _ := WithProvider(p, Config{CommandTimeoutMS: 20})
	got, err := r.MGet(context.Background(), []string{"first", "blocked", "never"})
	if !errors.Is(err, context.DeadlineExceeded) || got != nil {
		t.Fatalf("fallback deadline: %+v, %v", got, err)
	}
	// Close waits for the provider goroutine before inspecting its captured contexts.
	if err := r.Close(context.Background()); err != nil {
		t.Fatal(err)
	}
	if len(p.contexts) != 2 || p.contexts[0] != p.contexts[1] {
		t.Fatalf("fallback did not share one context: %+v", p.contexts)
	}
}
