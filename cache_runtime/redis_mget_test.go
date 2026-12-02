package cacheruntime

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
)

type interruptedBatchConn struct {
	net.Conn
	interrupt *atomic.Bool
	replies   io.Reader
}

func (c interruptedBatchConn) Read(b []byte) (int, error) {
	if c.interrupt.Load() {
		return c.replies.Read(b)
	}
	return c.Conn.Read(b)
}

func TestRedisMGetPreservesReceivedErrorBeforeDisconnect(t *testing.T) {
	for _, tc := range []struct {
		name, replies string
		keys          []string
		wrongType     bool
	}{
		{"error then EOF", "-WRONGTYPE invalid value\r\n", []string{"list", "after"}, true},
		{"miss then error then EOF", "$-1\r\n-WRONGTYPE invalid value\r\n", []string{"missing", "list", "after"}, true},
		{"EOF before error", "", []string{"missing", "list"}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := miniredis.RunT(t)
			s.Lpush("list", "entry")
			var interrupt atomic.Bool
			client := redis.NewClient(&redis.Options{
				Addr: s.Addr(), MaxRetries: -1, ContextTimeoutEnabled: true,
				Dialer: func(ctx context.Context, network, addr string) (net.Conn, error) {
					conn, err := (&net.Dialer{}).DialContext(ctx, network, addr)
					if err != nil {
						return nil, err
					}
					return interruptedBatchConn{conn, &interrupt, strings.NewReader(tc.replies)}, nil
				},
			})
			defer client.Close()
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			if err := client.Ping(ctx).Err(); err != nil {
				t.Fatal(err)
			}
			// Feed complete RESP replies followed by EOF on the established connection.
			interrupt.Store(true)
			got, err := (&redisProvider{client}).MGet(ctx, tc.keys)
			if got != nil || err == nil || (tc.wrongType && !strings.HasPrefix(err.Error(), "WRONGTYPE")) ||
				(!tc.wrongType && !errors.Is(err, io.EOF)) {
				t.Fatalf("partial pipeline replies: %+v, %v", got, err)
			}
		})
	}
}

type mgetRequests struct {
	requests [][]string
	after    func()
}

func (h *mgetRequests) DialHook(next redis.DialHook) redis.DialHook { return next }
func (h *mgetRequests) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		if cmd.Name() == "get" {
			h.requests = append(h.requests, []string{cmd.Args()[1].(string)})
		}
		return next(ctx, cmd)
	}
}
func (h *mgetRequests) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		var keys []string
		for _, cmd := range cmds {
			if cmd.Name() != "get" {
				return next(ctx, cmds)
			}
			keys = append(keys, cmd.Args()[1].(string))
		}
		h.requests = append(h.requests, keys)
		err := next(ctx, cmds)
		if h.after != nil {
			h.after()
		}
		return err
	}
}

func TestRedisMGetBoundsPipelinesAndPreservesOrder(t *testing.T) {
	countKeys := make([]string, 1025)
	for i := range countKeys {
		countKeys[i] = fmt.Sprintf("key-%d", i)
	}
	for _, tc := range []struct {
		name string
		keys []string
		want []int
	}{
		{"count boundary", countKeys[:1024], []int{1024}},
		{"count split", countKeys, []int{1024, 1}},
		{"byte boundary", []string{strings.Repeat("x", (1<<20)-25), "tail"}, []int{1, 1}},
		{"byte split", []string{"head", strings.Repeat("x", 1<<19), strings.Repeat("界", (1<<19)/3), "tail"}, []int{2, 2}},
		{"oversized single key", []string{"head", strings.Repeat("x", 1<<20), "head", "tail"}, []int{1, 1, 2}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := miniredis.RunT(t)
			for i, key := range tc.keys {
				s.Set(key, fmt.Sprint(i))
			}
			client := redis.NewClient(&redis.Options{Addr: s.Addr(), MaxRetries: -1, ContextTimeoutEnabled: true})
			defer client.Close()
			hook := &mgetRequests{}
			client.AddHook(hook)
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			got, err := (&redisProvider{client}).MGet(ctx, tc.keys)
			if err != nil || len(got) != len(tc.keys) {
				t.Fatalf("values=%d err=%v", len(got), err)
			}
			for i, key := range tc.keys {
				want, _ := s.Get(key)
				if !got[i].Found || string(got[i].Data) != want {
					t.Fatalf("result %d: %+v, want %q", i, got[i], want)
				}
			}
			var sizes []int
			for _, keys := range hook.requests {
				sizes = append(sizes, len(keys))
				var wire bytes.Buffer
				for _, key := range keys {
					fmt.Fprintf(&wire, "*2\r\n$3\r\nGET\r\n$%d\r\n%s\r\n", len(key), key)
				}
				if len(keys) > 1024 || (len(keys) > 1 && wire.Len() > 1<<20) {
					t.Fatalf("unbounded pipeline: keys=%d bytes=%d", len(keys), wire.Len())
				}
			}
			if !reflect.DeepEqual(sizes, tc.want) {
				t.Fatalf("request sizes=%v, want %v", sizes, tc.want)
			}
		})
	}
}

func TestRedisMGetCancellationStopsLaterBatches(t *testing.T) {
	s := miniredis.RunT(t)
	client := redis.NewClient(&redis.Options{Addr: s.Addr(), MaxRetries: -1, ContextTimeoutEnabled: true})
	defer client.Close()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	hook := &mgetRequests{after: cancel}
	client.AddHook(hook)
	got, err := (&redisProvider{client}).MGet(ctx, make([]string, 1025))
	if !errors.Is(err, context.Canceled) || got != nil || len(hook.requests) != 1 || len(hook.requests[0]) != 1024 {
		t.Fatalf("cancellation: values=%d err=%v requests=%d", len(got), err, len(hook.requests))
	}
}

func TestRedisMGetStopsAtEarlierBatchError(t *testing.T) {
	s := miniredis.RunT(t)
	s.Lpush("list", "entry")
	client := redis.NewClient(&redis.Options{Addr: s.Addr(), MaxRetries: -1, ContextTimeoutEnabled: true})
	defer client.Close()
	hook := &mgetRequests{}
	client.AddHook(hook)
	keys := make([]string, 1025)
	keys[1023] = "list"
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	got, err := (&redisProvider{client}).MGet(ctx, keys)
	if got != nil || err == nil || !strings.HasPrefix(err.Error(), "WRONGTYPE") ||
		len(hook.requests) != 1 || len(hook.requests[0]) != 1024 {
		t.Fatalf("early batch error: values=%d err=%v requests=%d", len(got), err, len(hook.requests))
	}
}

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

func TestMGetCancellationRetainsSlotAndCloseWaits(t *testing.T) {
	p := &blockedBatchProvider{blockedProvider{started: make(chan struct{}), release: make(chan struct{})}}
	r, _ := WithProvider(p, Config{CommandTimeoutMS: 60000, MaxInflight: 1})
	defer func() {
		close(p.release)
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if err := r.Close(ctx); err != nil {
			t.Error(err)
		}
		if err := r.Close(ctx); err != nil || p.closed.Load() != 1 {
			t.Errorf("provider close: %v, count=%d", err, p.closed.Load())
		}
	}()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan error, 1)
	go func() {
		_, err := r.MGet(ctx, []string{"one", "two", "one"})
		done <- err
	}()
	select {
	case <-p.started:
	case <-time.After(5 * time.Second):
		t.Fatal("batch did not enter provider")
	}
	cancel()
	select {
	case err := <-done:
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("batch cancellation: %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("batch caller did not return after cancellation")
	}
	pingCtx, cancelPing := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer cancelPing()
	if err := r.Ping(pingCtx); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("cancelled batch released slot: %v", err)
	}
	closeCtx, cancelClose := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer cancelClose()
	if err := r.Close(closeCtx); !errors.Is(err, context.DeadlineExceeded) {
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
