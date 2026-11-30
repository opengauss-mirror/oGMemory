// Package pathlock coordinates exact business paths, independently of CacheFS.
package pathlock

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	cache "github.com/ogmemory/cache-runtime"
	"github.com/ogmemory/cache-runtime/internal/contracts"
	"path"
	"regexp"
	"strconv"
	"strings"
	"time"
)

const Contract = contracts.PathLockExact

var namePattern = regexp.MustCompile(`^[A-Za-z0-9_-]{1,128}$`)
var ownerPattern = regexp.MustCompile(`^[a-f0-9]{32}$`)

type Config struct {
	Backend   string `yaml:"backend" json:"backend"`
	Namespace string `yaml:"namespace" json:"namespace"`
	LeaseMS   int    `yaml:"lease_ms" json:"lease_ms"`
}

func (c Config) Validate() error {
	if c.Backend != "cache" {
		return nil
	}
	if !namePattern.MatchString(c.Namespace) || (c.LeaseMS != 0 && (c.LeaseMS < 1000 || c.LeaseMS > 300000)) {
		return fmt.Errorf("%w: pathlock namespace or lease_ms", cache.ErrInvalidArgument)
	}
	return nil
}

type Request struct {
	Op          string     `json:"op"`
	Scope       string     `json:"scope"`
	Path        string     `json:"path"`
	Owner       string     `json:"owner"`
	Leases      []LeaseRef `json:"leases,omitempty"`
	TimeoutMS   int        `json:"timeout_ms,omitempty"`
	MountPrefix *string    `json:"mount_prefix,omitempty"`
}
type LeaseRef struct {
	Path  string `json:"path"`
	Owner string `json:"owner"`
}
type Result struct {
	Contract string   `json:"contract"`
	Status   string   `json:"status"`
	Retired  []string `json:"retired,omitempty"`
	LeaseMS  int      `json:"lease_ms"`
	Statuses []string `json:"statuses,omitempty"`
}
type Engine struct {
	runtime cache.Runtime
	config  Config
}

func New(ctx context.Context, r cache.Runtime, c Config) (*Engine, error) {
	if c.Backend != "cache" {
		return nil, cache.ErrUnsupported
	}
	if err := c.Validate(); err != nil {
		return nil, err
	}
	if c.LeaseMS == 0 {
		c.LeaseMS = 60000
	}
	if err := cache.CheckCoordination(ctx, r); err != nil {
		return nil, err
	}
	e := &Engine{r, c}
	if _, err := e.Execute(ctx, Request{Op: "probe"}); err != nil {
		return nil, err
	}
	if _, err := e.refreshBatch(ctx, Request{Op: "refresh_batch"}, true); err != nil {
		return nil, err
	}
	return e, nil
}
func (e *Engine) Execute(ctx context.Context, q Request) (Result, error) {
	result := Result{}
	if q.TimeoutMS < 0 || q.TimeoutMS > 300000 || (q.TimeoutMS != 0 && q.Op != "refresh_batch") {
		return result, cache.ErrInvalidArgument
	}
	if q.TimeoutMS > 0 {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, time.Duration(q.TimeoutMS)*time.Millisecond)
		defer cancel()
	}
	if q.Op == "refresh_batch" {
		return e.refreshBatch(ctx, q, false)
	}
	if len(q.Leases) != 0 {
		return result, cache.ErrInvalidArgument
	}
	switch q.Op {
	case "probe", "acquire", "activate", "refresh", "owned", "release":
	default:
		return result, cache.ErrInvalidArgument
	}
	keys := []string{}
	if q.Op != "probe" {
		key, err := e.key(q.Scope, q.Path, q.Owner, q.MountPrefix)
		if err != nil {
			return result, err
		}
		keys = []string{key}
	}
	raw, err := cache.ExecuteProgram(ctx, e.runtime, cache.Program{ID: Contract, Keys: keys,
		Args: []string{q.Op, q.Owner, strconv.Itoa(e.config.LeaseMS)}})
	if err != nil {
		return result, err
	}
	if len(raw) > 8192 || json.Unmarshal(raw, &result) != nil {
		return Result{}, cache.ErrInvalidData
	}
	allowed := map[string]bool{"ready": true, "pending": true, "acquired": true, "conflict": true, "lost": true, "released": true}
	if result.Contract != Contract || !allowed[result.Status] || result.LeaseMS != e.config.LeaseMS || len(result.Retired) > 64 {
		return Result{}, cache.ErrInvalidData
	}
	for _, owner := range result.Retired {
		if !ownerPattern.MatchString(owner) || owner == q.Owner {
			return Result{}, cache.ErrInvalidData
		}
	}
	if q.Op == "probe" && result.Status != "ready" {
		return Result{}, cache.ErrUnsupported
	}
	return result, nil
}

func (e *Engine) key(scope, logicalPath, owner string, mountPrefix *string) (string, error) {
	marker := "/accounts/" + scope + "/"
	index := strings.Index(logicalPath, "/accounts/")
	if mountPrefix != nil {
		prefix := *mountPrefix
		if prefix != "" && (!strings.HasPrefix(prefix, "/") || path.Clean(prefix) != prefix) {
			return "", cache.ErrInvalidArgument
		}
		// The Python filesystem owns its configured prefix. Do not infer it
		// from directory names inside either the prefix or the resource path.
		prefix = strings.TrimSuffix(prefix, "/")
		if !strings.HasPrefix(logicalPath, prefix+marker) {
			return "", cache.ErrInvalidArgument
		}
		index = len(prefix)
	}
	if scope == "" || scope == "." || scope == ".." || len(scope) > 256 || strings.ContainsAny(scope, "/\\\x00") ||
		!ownerPattern.MatchString(owner) || len(logicalPath) > 4096 || !strings.HasPrefix(logicalPath, "/") ||
		path.Clean(logicalPath) != logicalPath || index < 0 || !strings.HasPrefix(logicalPath[index:], marker) {
		return "", cache.ErrInvalidArgument
	}
	sum, account := sha256.Sum256([]byte(logicalPath)), sha256.Sum256([]byte(scope))
	return "ogmemory:pathlock:" + e.config.Namespace + ":{" + hex.EncodeToString(account[:]) + "}:" + hex.EncodeToString(sum[:]), nil
}

const BatchContract = contracts.PathLockRefreshBatch
const MaxRefreshBatch = 64

func (e *Engine) refreshBatch(ctx context.Context, q Request, probe bool) (Result, error) {
	if (!probe && len(q.Leases) == 0) || len(q.Leases) > MaxRefreshBatch || q.Path != "" || q.Owner != "" {
		return Result{}, cache.ErrInvalidArgument
	}
	keys := make([]string, 0, len(q.Leases))
	args := []string{strconv.Itoa(e.config.LeaseMS)}
	seen := make(map[string]bool)
	for _, lease := range q.Leases {
		key, err := e.key(q.Scope, lease.Path, lease.Owner, q.MountPrefix)
		if err != nil {
			return Result{}, err
		}
		if seen[key] {
			return Result{}, cache.ErrInvalidArgument
		}
		seen[key] = true
		keys = append(keys, key)
		args = append(args, lease.Owner)
	}
	raw, err := cache.ExecuteProgram(ctx, e.runtime, cache.Program{ID: BatchContract, Keys: keys, Args: args})
	if err != nil {
		return Result{}, err
	}
	var result Result
	if len(raw) > 8192 || json.Unmarshal(raw, &result) != nil || result.Contract != BatchContract ||
		result.LeaseMS != e.config.LeaseMS || len(result.Statuses) != len(keys) ||
		(probe && result.Status != "ready") || (!probe && result.Status != "refreshed") {
		return Result{}, cache.ErrInvalidData
	}
	for _, status := range result.Statuses {
		if status != "pending" && status != "acquired" && status != "lost" && status != "error" {
			return Result{}, cache.ErrInvalidData
		}
	}
	return result, nil
}
