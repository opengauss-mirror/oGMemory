package pathlock

import (
	"context"
	"errors"
	"fmt"
	"github.com/alicebob/miniredis/v2"
	cache "github.com/ogmemory/cache-runtime"
	"github.com/ogmemory/cache-runtime/internal/programs"
	"github.com/redis/go-redis/v9"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"
)

// Miniredis supplies atomic Lua and server time. Real Redis configuration is
// tested at the deployed AGFS boundary, without changing a shared Redis server.
type scriptProvider struct {
	cache.Provider
	client *redis.Client
}

func (p *scriptProvider) Close() error { return p.client.Close() }
func (p *scriptProvider) ExecuteProgram(ctx context.Context, q cache.Program) ([]byte, error) {
	args := make([]interface{}, len(q.Args))
	for i, a := range q.Args {
		args[i] = a
	}
	source, ok := programs.RedisSource(q.ID)
	if !ok {
		return nil, cache.ErrUnsupported
	}
	text, err := p.client.Eval(ctx, source, q.Keys, args...).Text()
	return []byte(text), err
}
func setup(t *testing.T) (*Engine, *miniredis.Miniredis) {
	t.Helper()
	s := miniredis.RunT(t)
	s.SetTime(time.Unix(1000, 0))
	r, err := cache.WithProvider(&scriptProvider{client: redis.NewClient(&redis.Options{Addr: s.Addr()})}, cache.Config{CommandTimeoutMS: 2000})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { r.Close(context.Background()) })
	e, err := New(context.Background(), r, Config{Backend: "cache", Namespace: "test", LeaseMS: 1000})
	if err != nil {
		t.Fatal(err)
	}
	return e, s
}
func request(owner, op string) Request {
	return Request{Op: op, Scope: "acme", Path: "/local/accounts/acme/users/alice/resource", Owner: owner}
}
func execute(t *testing.T, e *Engine, q Request, want string) Result {
	t.Helper()
	result, err := e.Execute(context.Background(), q)
	if err != nil || result.Status != want {
		t.Fatalf("%s: %+v %v; want %s", q.Op, result, err, want)
	}
	return result
}
func TestLeaseRecoveryRetainsRetiredOwners(t *testing.T) {
	e, s := setup(t)
	a, b, c := fmt.Sprintf("%032x", 1), fmt.Sprintf("%032x", 2), fmt.Sprintf("%032x", 3)
	execute(t, e, request(a, "acquire"), "pending")
	execute(t, e, request(a, "owned"), "lost")
	execute(t, e, request(a, "activate"), "acquired")
	execute(t, e, request(b, "acquire"), "conflict")
	execute(t, e, request(a, "refresh"), "acquired")
	s.SetTime(time.Unix(1002, 0))
	r := execute(t, e, request(b, "acquire"), "pending")
	if len(r.Retired) != 1 || r.Retired[0] != a {
		t.Fatal(r)
	}
	execute(t, e, request(a, "release"), "lost")
	execute(t, e, request(a, "refresh"), "lost")
	// Crash during cleanup: a successor must recover the entire chain.
	s.SetTime(time.Unix(1004, 0))
	r = execute(t, e, request(c, "acquire"), "pending")
	if len(r.Retired) != 2 || r.Retired[0] != a || r.Retired[1] != b {
		t.Fatal(r)
	}
	execute(t, e, request(b, "activate"), "lost")
	execute(t, e, request(c, "activate"), "acquired")
	execute(t, e, request(c, "release"), "released")
	r = execute(t, e, request(a, "acquire"), "pending")
	if len(r.Retired) != 0 {
		t.Fatal(r)
	}
}
func TestOnlyOneConcurrentOwner(t *testing.T) {
	e, _ := setup(t)
	var wg sync.WaitGroup
	owners := make(chan string, 32)
	for i := 0; i < 32; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			q := request(fmt.Sprintf("%032x", i), "acquire")
			r, err := e.Execute(context.Background(), q)
			if err != nil {
				t.Error(err)
			}
			if r.Status == "pending" {
				owners <- q.Owner
			}
		}(i)
	}
	wg.Wait()
	close(owners)
	n := 0
	for range owners {
		n++
	}
	if n != 1 {
		t.Fatal(n)
	}
}
func TestPathScopeAndCancellation(t *testing.T) {
	e, _ := setup(t)
	q := request(fmt.Sprintf("%032x", 1), "acquire")
	for _, path := range []string{"/local/accounts/other/a", "/local/accounts/acme/a/../b", "relative", "/", "/local/accounts/acme/a/"} {
		q.Path = path
		_, err := e.Execute(context.Background(), q)
		if !errors.Is(err, cache.ErrInvalidArgument) {
			t.Fatalf("%s %v", path, err)
		}
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := e.Execute(ctx, request(fmt.Sprintf("%032x", 1), "acquire")); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}

func TestScopeIsolationAndIdempotency(t *testing.T) {
	e, _ := setup(t)
	owner := fmt.Sprintf("%032x", 1)
	a := request(owner, "acquire")
	execute(t, e, a, "pending")
	execute(t, e, a, "pending")
	a.Op = "activate"
	execute(t, e, a, "acquired")
	execute(t, e, a, "acquired")
	b := request(fmt.Sprintf("%032x", 2), "acquire")
	b.Scope = "other"
	b.Path = "/local/accounts/other/users/alice/resource"
	execute(t, e, b, "pending")
	b.Scope = "租户.example"
	b.Path = "/local/accounts/租户.example/users/alice/resource"
	execute(t, e, b, "pending")
}

func TestPendingRefreshPreservesRecoveryAndDoesNotActivate(t *testing.T) {
	e, s := setup(t)
	a, b, c := fmt.Sprintf("%032x", 1), fmt.Sprintf("%032x", 2), fmt.Sprintf("%032x", 3)
	execute(t, e, request(a, "acquire"), "pending")
	s.SetTime(time.Unix(1002, 0))
	execute(t, e, request(b, "acquire"), "pending")
	for tick := 1; tick < 8; tick++ {
		s.SetTime(time.Unix(1002, int64(tick)*500000000))
		execute(t, e, request(b, "refresh"), "pending")
		execute(t, e, request(b, "owned"), "lost")
		execute(t, e, request(c, "acquire"), "conflict")
	}
	// Recovery crashes after several renewals; no retired token may disappear.
	s.SetTime(time.Unix(1008, 0))
	r := execute(t, e, request(c, "acquire"), "pending")
	if len(r.Retired) != 2 || r.Retired[0] != a || r.Retired[1] != b {
		t.Fatal(r)
	}
	execute(t, e, request(b, "refresh"), "lost")
	execute(t, e, request(c, "activate"), "acquired")
}

func TestBatchRefreshPreservesOrderOwnershipAndRecovery(t *testing.T) {
	e, s := setup(t)
	owner := fmt.Sprintf("%032x", 1)
	leases := make([]LeaseRef, 5)
	for i := range leases {
		q := request(owner, "acquire")
		q.Path += fmt.Sprintf("-%d", i)
		leases[i] = LeaseRef{Path: q.Path, Owner: owner}
		if i != 2 {
			execute(t, e, q, "pending")
		}
		if i == 1 {
			q.Op = "activate"
			execute(t, e, q, "acquired")
		}
	}
	leases[3].Owner = fmt.Sprintf("%032x", 2)
	corrupt, _ := e.key("acme", leases[4].Path, owner, nil)
	s.Set(corrupt, `{broken`)
	s.SetTime(time.Unix(1000, 700000000))
	result, err := e.Execute(context.Background(), Request{Op: "refresh_batch", Scope: "acme", Leases: leases})
	if err != nil {
		t.Fatal(err)
	}
	want := []string{"pending", "acquired", "lost", "lost", "error"}
	if !reflect.DeepEqual(result.Statuses, want) {
		t.Fatalf("%v want %v", result.Statuses, want)
	}
	s.SetTime(time.Unix(1001, 200000000))
	q := request(owner, "owned")
	q.Path = leases[1].Path
	execute(t, e, q, "acquired")
	// Renewal did not activate pending recovery or resurrect someone else's lease.
	q.Path = leases[0].Path
	execute(t, e, q, "lost")
	q.Op = "activate"
	execute(t, e, q, "acquired")
	q.Path, q.Op = leases[3].Path, "owned"
	execute(t, e, q, "lost")
}

func TestBatchValidatesAllInputsBeforeMutationAndNeverResurrects(t *testing.T) {
	e, s := setup(t)
	owner := fmt.Sprintf("%032x", 1)
	q := request(owner, "acquire")
	execute(t, e, q, "pending")
	for _, leases := range [][]LeaseRef{
		nil,
		{{Path: q.Path, Owner: owner}, {Path: "/local/accounts/other/node", Owner: owner}},
		{{Path: q.Path, Owner: owner}, {Path: q.Path, Owner: owner}},
		make([]LeaseRef, MaxRefreshBatch+1),
	} {
		s.SetTime(time.Unix(1000, 700000000))
		if _, err := e.Execute(context.Background(), Request{Op: "refresh_batch", Scope: "acme", Leases: leases}); !errors.Is(err, cache.ErrInvalidArgument) {
			t.Fatal(err)
		}
	}
	s.SetTime(time.Unix(1001, 200000000))
	result, err := e.Execute(context.Background(), Request{Op: "refresh_batch", Scope: "acme", Leases: []LeaseRef{{Path: q.Path, Owner: owner}}})
	if err != nil || !reflect.DeepEqual(result.Statuses, []string{"lost"}) {
		t.Fatalf("%+v %v", result, err)
	}
	execute(t, e, request(owner, "activate"), "lost")
}

func TestSingleAndBatchRefreshShareLeaseRules(t *testing.T) {
	owner := fmt.Sprintf("%032x", 1)
	for _, tc := range []struct {
		name, record, status string
		invalid              bool
	}{
		{name: "pending", record: `{"owner":"` + owner + `","expires":1001000,"retired":["bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"],"active":false}`, status: "pending"},
		{name: "active", record: `{"owner":"` + owner + `","expires":1001000,"retired":[],"active":true}`, status: "acquired"},
		{name: "expired boundary", record: `{"owner":"` + owner + `","expires":1000000,"retired":[],"active":true}`, status: "lost"},
		{name: "wrong owner", record: `{"owner":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","expires":1001000,"retired":[],"active":true}`, status: "lost"},
		{name: "corrupt JSON", record: `{broken`, invalid: true},
		{name: "scalar JSON", record: `true`, invalid: true},
		{name: "bad active", record: `{"owner":"` + owner + `","expires":1001000,"retired":[],"active":"true"}`, invalid: true},
		{name: "missing retired", record: `{"owner":"` + owner + `","expires":1001000,"active":true}`, invalid: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e, s := setup(t)
			q := request(owner, "refresh")
			key, err := e.key(q.Scope, q.Path, q.Owner, nil)
			if err != nil {
				t.Fatal(err)
			}
			s.Set(key, tc.record)
			single, singleErr := e.Execute(context.Background(), q)
			singleRecord, _ := s.Get(key)
			s.Set(key, tc.record)
			batch, batchErr := e.Execute(context.Background(), Request{Op: "refresh_batch", Scope: q.Scope, Leases: []LeaseRef{{Path: q.Path, Owner: q.Owner}}})
			batchRecord, _ := s.Get(key)
			if batchErr != nil || singleRecord != batchRecord {
				t.Fatalf("single=%s batch=%s error=%v", singleRecord, batchRecord, batchErr)
			}
			if tc.invalid {
				if singleErr == nil || !reflect.DeepEqual(batch.Statuses, []string{"error"}) {
					t.Fatalf("%+v %v %+v", single, singleErr, batch)
				}
				if batchRecord != tc.record {
					t.Fatal("invalid record mutated")
				}
			} else if singleErr != nil || single.Status != tc.status || !reflect.DeepEqual(batch.Statuses, []string{tc.status}) {
				t.Fatalf("%+v %v %+v want %s", single, singleErr, batch, tc.status)
			}
		})
	}
}

// The consumer deadline bounds the managed provider call for both HTTP and native callers.
type deadlineProvider struct {
	*scriptProvider
	seen chan deadlineObservation
}

type deadlineObservation struct {
	deadline time.Time
	entered  time.Time
}

func (p *deadlineProvider) ExecuteProgram(ctx context.Context, q cache.Program) ([]byte, error) {
	if q.ID == BatchContract && len(q.Keys) > 0 {
		deadline, _ := ctx.Deadline()
		p.seen <- deadlineObservation{deadline: deadline, entered: time.Now()}
		<-ctx.Done()
		return nil, ctx.Err()
	}
	return p.scriptProvider.ExecuteProgram(ctx, q)
}
func TestRefreshRequestBudgetBoundsProviderAndPreservesCallerDeadline(t *testing.T) {
	s := miniredis.RunT(t)
	p := &deadlineProvider{scriptProvider: &scriptProvider{client: redis.NewClient(&redis.Options{Addr: s.Addr()})}, seen: make(chan deadlineObservation, 1)}
	r, err := cache.WithProvider(p, cache.Config{CommandTimeoutMS: 60000})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { r.Close(context.Background()) })
	e, err := New(context.Background(), r, Config{Backend: "cache", Namespace: "test", LeaseMS: 1000})
	if err != nil {
		t.Fatal(err)
	}
	for _, callerBudget := range []time.Duration{60 * time.Second, 10 * time.Second} {
		func() {
			ctx, cancel := context.WithTimeout(context.Background(), callerBudget)
			defer cancel()
			before := make(chan time.Time, 1)
			done := make(chan error, 1)
			go func() {
				before <- time.Now()
				_, err := e.Execute(ctx, Request{Op: "refresh_batch", Scope: "acme", TimeoutMS: 30000,
					Leases: []LeaseRef{{Path: "/local/accounts/acme/node", Owner: fmt.Sprintf("%032x", 1)}}})
				done <- err
			}()
			var observed deadlineObservation
			select {
			case observed = <-p.seen:
			case <-time.After(5 * time.Second):
				t.Fatal("provider did not enter before the observation timeout")
			}
			parentDeadline, _ := ctx.Deadline()
			if callerBudget < 30*time.Second {
				if !observed.deadline.Equal(parentDeadline) {
					t.Fatalf("provider deadline %v differs from caller deadline %v", observed.deadline, parentDeadline)
				}
			} else {
				var started time.Time
				select {
				case started = <-before:
				case <-time.After(5 * time.Second):
					t.Fatal("missing consumer dispatch timestamp")
				}
				earliest, latest := started.Add(30*time.Second), observed.entered.Add(30*time.Second)
				if observed.deadline.Before(earliest) || observed.deadline.After(latest) {
					t.Fatalf("provider deadline %v outside dispatch bounds [%v, %v]", observed.deadline, earliest, latest)
				}
			}
			cancel()
			select {
			case err := <-done:
				if !errors.Is(err, context.Canceled) && !errors.Is(err, context.DeadlineExceeded) {
					t.Fatal(err)
				}
			case <-time.After(5 * time.Second):
				t.Fatal("consumer did not return after cancellation")
			}
		}()
	}
}
func TestInvalidRefreshRequestBudgets(t *testing.T) {
	e, _ := setup(t)
	for _, budget := range []int{-1, 300001} {
		if _, err := e.Execute(context.Background(), Request{Op: "refresh_batch", TimeoutMS: budget}); !errors.Is(err, cache.ErrInvalidArgument) {
			t.Fatal(err)
		}
	}
	q := request(fmt.Sprintf("%032x", 1), "acquire")
	q.TimeoutMS = 1
	if _, err := e.Execute(context.Background(), q); !errors.Is(err, cache.ErrInvalidArgument) {
		t.Fatal(err)
	}
}

func TestExplicitMountPrefixPreservesAccountBoundaryForExactAndBatch(t *testing.T) {
	e, _ := setup(t)
	for i, prefix := range []string{"/local", "/local/accounts/archive", "/local/accounts/archive/accounts/snapshots", "/local/租户", "/", ""} {
		root := strings.TrimSuffix(prefix, "/")
		q := request(fmt.Sprintf("%032x", i+1), "acquire")
		q.MountPrefix = &prefix
		// Resource directories named accounts must not move the account root.
		q.Path = root + "/accounts/acme/node/accounts/other/item"
		execute(t, e, q, "pending")
		q.Op = "activate"
		execute(t, e, q, "acquired")
		result, err := e.Execute(context.Background(), Request{Op: "refresh_batch", Scope: "acme", MountPrefix: &prefix,
			Leases: []LeaseRef{{Path: q.Path, Owner: q.Owner}}})
		if err != nil || !reflect.DeepEqual(result.Statuses, []string{"acquired"}) {
			t.Fatalf("prefix=%q result=%+v err=%v", prefix, result, err)
		}
		q.Op = "release"
		execute(t, e, q, "released")
		// Matching a later accounts/acme marker must not admit another account.
		q.Path = root + "/accounts/other/node/accounts/acme/item"
		q.Op = "acquire"
		if _, err := e.Execute(context.Background(), q); !errors.Is(err, cache.ErrInvalidArgument) {
			t.Fatalf("cross-account prefix=%q: %v", prefix, err)
		}
		if _, err := e.Execute(context.Background(), Request{Op: "refresh_batch", Scope: "acme", MountPrefix: &prefix,
			Leases: []LeaseRef{{Path: q.Path, Owner: q.Owner}}}); !errors.Is(err, cache.ErrInvalidArgument) {
			t.Fatal(err)
		}
	}
	q := request(fmt.Sprintf("%032x", 1), "acquire")
	for _, prefix := range []string{"relative", "/local/../local", "/local//archive", "/local/"} {
		q.MountPrefix = &prefix
		if _, err := e.Execute(context.Background(), q); !errors.Is(err, cache.ErrInvalidArgument) {
			t.Fatalf("invalid prefix=%q: %v", prefix, err)
		}
	}
	prefix := "/local"
	legacy, err := e.key(q.Scope, q.Path, q.Owner, nil)
	if err != nil {
		t.Fatal(err)
	}
	explicit, err := e.key(q.Scope, q.Path, q.Owner, &prefix)
	if err != nil || legacy != explicit {
		t.Fatal("mount prefix changed existing lock key", err)
	}
}
