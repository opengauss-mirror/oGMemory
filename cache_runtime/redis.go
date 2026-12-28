package cacheruntime

import (
	"context"
	"encoding/json"
	"fmt"
	"github.com/ogmemory/cache-runtime/internal/programs"
	"github.com/redis/go-redis/v9"
	"os"
	"strconv"
	"time"
)

type redisParams struct {
	Mode             string   `json:"mode"`
	Endpoints        []string `json:"endpoints"`
	PoolSize         int      `json:"pool_size"`
	ConnectTimeoutMS int      `json:"connect_timeout_ms"`
	PasswordEnv      string   `json:"password_env"`
}

func parseRedis(params map[string]interface{}) (redisParams, error) {
	var p redisParams
	b, e := json.Marshal(params)
	if e != nil {
		return p, ErrInvalidArgument
	}
	if e = json.Unmarshal(b, &p); e != nil {
		return p, ErrInvalidArgument
	}
	if p.Mode != "" && p.Mode != "standalone" {
		return p, fmt.Errorf("%w: only Redis standalone is supported", ErrUnsupported)
	}
	if len(p.Endpoints) != 1 || p.PoolSize < 0 || p.PoolSize > 4096 || p.ConnectTimeoutMS < 0 || p.ConnectTimeoutMS > 60000 {
		return p, ErrInvalidArgument
	}
	return p, nil
}
func validateRedis(params map[string]interface{}) error {
	p, e := parseRedis(params)
	if e != nil {
		return e
	}
	_, e = redis.ParseURL(p.Endpoints[0])
	if e != nil {
		return fmt.Errorf("%w: Redis endpoint", ErrInvalidArgument)
	}
	return nil
}

type redisProvider struct{ client *redis.Client }

func newRedis(params map[string]interface{}) (Provider, error) {
	p, e := parseRedis(params)
	if e != nil {
		return nil, e
	}
	o, e := redis.ParseURL(p.Endpoints[0])
	if e != nil {
		return nil, ErrInvalidArgument
	}
	if p.PoolSize == 0 {
		p.PoolSize = 32
	}
	if p.ConnectTimeoutMS == 0 {
		p.ConnectTimeoutMS = 1000
	}
	o.PoolSize = p.PoolSize
	o.DialTimeout = time.Duration(p.ConnectTimeoutMS) * time.Millisecond
	o.ContextTimeoutEnabled = true
	o.MaxRetries = -1
	if p.PasswordEnv != "" {
		v, ok := os.LookupEnv(p.PasswordEnv)
		if !ok {
			return nil, fmt.Errorf("%w: Redis password environment variable not set", ErrInvalidArgument)
		}
		o.Password = v
	}
	return &redisProvider{redis.NewClient(o)}, nil
}
func (r *redisProvider) Get(c context.Context, k string) (Value, error) {
	v, e := r.client.Get(c, k).Bytes()
	if e == redis.Nil {
		return Value{}, nil
	}
	if e != nil {
		return Value{}, e
	}
	return Value{v, true}, nil
}
func (r *redisProvider) MGet(c context.Context, keys []string) ([]Value, error) {
	values := make([]Value, len(keys))
	for start := 0; start < len(keys); {
		if err := c.Err(); err != nil {
			return nil, err
		}
		end, requestBytes := start, 0
		for end < len(keys) && end-start < maxRedisBatchKeys {
			// RESP: *2\r\n$3\r\nGET\r\n$<length>\r\n<key>\r\n.
			size := 18 + len(strconv.Itoa(len(keys[end]))) + len(keys[end])
			if size > maxRedisBatchBytes-requestBytes {
				break
			}
			requestBytes += size
			end++
		}
		if end == start {
			// Preserve Get compatibility for a key larger than the pipeline budget.
			end++
		}
		if err := r.mgetBatch(c, keys[start:end], values[start:end]); err != nil {
			return nil, err
		}
		start = end
	}
	return values, nil
}

const maxRedisBatchKeys = 1024
const maxRedisBatchBytes = 1 << 20

func (r *redisProvider) mgetBatch(c context.Context, keys []string, values []Value) error {
	if len(keys) == 1 {
		value, err := r.Get(c, keys[0])
		values[0] = value
		return err
	}
	// Pipeline GETs to preserve wrong-type errors, which Redis MGET treats as misses.
	pipe := r.client.Pipeline()
	commands := make([]*redis.StringCmd, len(keys))
	for i, key := range keys {
		commands[i] = pipe.Get(c, key)
	}
	_, execErr := pipe.Exec(c)
	for i, command := range commands {
		data, err := command.Bytes()
		if err == redis.Nil {
			continue
		}
		if err != nil {
			return err
		}
		values[i] = Value{Data: data, Found: true}
	}
	if execErr != nil && execErr != redis.Nil {
		return execErr
	}
	return nil
}
func (r *redisProvider) getNonEmpty(c context.Context, k string, maxBytes int) (Value, error) {
	// Redis range endpoints are inclusive. One extra byte detects an
	// oversized value without fetching or returning the complete value.
	v, err := r.client.GetRange(c, k, 0, int64(maxBytes)).Bytes()
	if err == redis.Nil {
		return Value{}, nil
	}
	return nonEmpty(Value{Data: v, Found: true}, err, maxBytes)
}
func (r *redisProvider) Set(c context.Context, k string, v []byte, t time.Duration) error {
	return r.client.Set(c, k, v, t).Err()
}
func (r *redisProvider) Delete(c context.Context, keys []string) (uint64, error) {
	if len(keys) == 0 {
		return 0, nil
	}
	n, e := r.client.Del(c, keys...).Result()
	return uint64(n), e
}
func (r *redisProvider) Ping(c context.Context) error { return r.client.Ping(c).Err() }
func (r *redisProvider) Close() error                 { return r.client.Close() }

// ExecuteProgram uses the Redis script cache. Only an explicit NOSCRIPT permits
// fallback to EVAL; timeouts and unknown mutation results are never retried.
func (r *redisProvider) ExecuteProgram(ctx context.Context, p Program) ([]byte, error) {
	source, ok := programs.RedisSource(p.ID)
	if !ok {
		return nil, fmt.Errorf("%w: atomic program %s", ErrUnsupported, p.ID)
	}
	return r.executeScript(ctx, redis.NewScript(source), p.Keys, p.Args)
}

func (r *redisProvider) executeScript(ctx context.Context, script *redis.Script, keys, values []string) ([]byte, error) {
	args := make([]interface{}, len(values))
	for i, value := range values {
		args[i] = value
	}
	value, err := script.Run(ctx, r.client, keys, args...).Text()
	return []byte(value), err
}

// Coordination records must never disappear through capacity eviction.
func (r *redisProvider) CheckCoordination(ctx context.Context) error {
	for name, wanted := range map[string]string{"maxmemory-policy": "noeviction", "appendonly": "yes", "appendfsync": "always"} {
		settings, err := r.client.ConfigGet(ctx, name).Result()
		if err != nil {
			return err
		}
		if settings[name] != wanted {
			return fmt.Errorf("%w: pathlock requires Redis %s=%s", ErrInvalidArgument, name, wanted)
		}
	}
	return nil
}
