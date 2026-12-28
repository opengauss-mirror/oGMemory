package cacheruntime

import (
	"context"
	"errors"
	"net"
	"reflect"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
)

type programHook struct {
	commands  []string
	loseReply bool
}

func (h *programHook) DialHook(next redis.DialHook) redis.DialHook { return next }
func (h *programHook) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return next
}
func (h *programHook) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		if cmd.Name() != "eval" && cmd.Name() != "evalsha" {
			return next(ctx, cmd)
		}
		h.commands = append(h.commands, cmd.Name())
		err := next(ctx, cmd)
		if h.loseReply && err == nil {
			return &net.OpError{Op: "read", Net: "tcp", Err: context.DeadlineExceeded}
		}
		return err
	}
}
func TestRedisProgramsUseSHAAndReloadOnlyOnNoScript(t *testing.T) {
	s := miniredis.RunT(t)
	client := redis.NewClient(&redis.Options{Addr: s.Addr(), MaxRetries: -1})
	defer client.Close()
	hook := &programHook{}
	client.AddHook(hook)
	r := &redisProvider{client: client}
	ctx := context.Background()
	script := redis.NewScript(`return tostring(redis.call('INCR', KEYS[1]))`)
	keys := []string{"counter"}
	for _, want := range []string{"1", "2"} {
		got, err := r.executeScript(ctx, script, keys, nil)
		if err != nil || string(got) != want {
			t.Fatalf("%s %v", got, err)
		}
	}
	if want := []string{"evalsha", "eval", "evalsha"}; !reflect.DeepEqual(hook.commands, want) {
		t.Fatal(hook.commands)
	}
	if err := client.ScriptFlush(ctx).Err(); err != nil {
		t.Fatal(err)
	}
	hook.commands = nil
	if got, err := r.executeScript(ctx, script, keys, nil); err != nil || string(got) != "3" {
		t.Fatalf("%s %v", got, err)
	}
	if want := []string{"evalsha", "eval"}; !reflect.DeepEqual(hook.commands, want) {
		t.Fatal(hook.commands)
	}
	// A mutation happened but its response was lost: do not execute it twice.
	hook.commands, hook.loseReply = nil, true
	if _, err := r.executeScript(ctx, script, keys, nil); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(hook.commands, []string{"evalsha"}) {
		t.Fatal(hook.commands)
	}
	if got, err := s.Get("counter"); err != nil || got != "4" {
		t.Fatalf("%s %v", got, err)
	}
	// Ordinary Redis script errors must not trigger EVAL either.
	hook.loseReply, hook.commands = false, nil
	script = redis.NewScript(`return redis.error_reply('ERR rejected')`)
	for i := 0; i < 2; i++ {
		if _, err := r.executeScript(context.Background(), script, keys, nil); err == nil {
			t.Fatal("error accepted")
		}
	}
	if !reflect.DeepEqual(hook.commands, []string{"evalsha", "eval", "evalsha"}) {
		t.Fatal(hook.commands)
	}
}

func TestRedisProgramCancelledBeforeExecution(t *testing.T) {
	s := miniredis.RunT(t)
	client := redis.NewClient(&redis.Options{Addr: s.Addr(), MaxRetries: -1})
	defer client.Close()
	r := &redisProvider{client: client}
	ctx, cancel := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	defer cancel()
	if _, err := r.executeScript(ctx, redis.NewScript(`redis.call('SET', KEYS[1], '1')`), []string{"unused"}, nil); err == nil {
		t.Fatal("cancelled mutation accepted")
	}
	if s.Exists("unused") {
		t.Fatal("cancelled call mutated data")
	}
}

func TestRedisUnknownProgramCannotExecuteOrMutate(t *testing.T) {
	s := miniredis.RunT(t)
	client := redis.NewClient(&redis.Options{Addr: s.Addr(), MaxRetries: -1})
	defer client.Close()
	r := &redisProvider{client: client}
	if _, err := r.ExecuteProgram(context.Background(), Program{ID: "unregistered.v1", Keys: []string{"untouched"}, Args: []string{"value"}}); !errors.Is(err, ErrUnsupported) {
		t.Fatal(err)
	}
	if s.CommandCount() != 0 || s.Exists("untouched") {
		t.Fatal("unknown ID reached Redis")
	}
}
