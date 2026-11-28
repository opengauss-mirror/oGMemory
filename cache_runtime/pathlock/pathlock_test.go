package pathlock

import (
	"context"
	"errors"
	"fmt"
	"github.com/alicebob/miniredis/v2"
	cache "github.com/ogmemory/cache-runtime"
	"github.com/redis/go-redis/v9"
	"reflect"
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
	text, err := p.client.Eval(ctx, q.Source, q.Keys, args...).Text()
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
	corrupt, _ := e.key("acme", leases[4].Path, owner)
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
