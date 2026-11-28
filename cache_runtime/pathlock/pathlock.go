// Package pathlock coordinates exact business paths, independently of CacheFS.
package pathlock

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	cache "github.com/ogmemory/cache-runtime"
	"path"
	"regexp"
	"strconv"
	"strings"
)

const Contract = "ogmemory.pathlock.exact.v1"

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
	Op     string     `json:"op"`
	Scope  string     `json:"scope"`
	Path   string     `json:"path"`
	Owner  string     `json:"owner"`
	Leases []LeaseRef `json:"leases,omitempty"`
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
		key, err := e.key(q.Scope, q.Path, q.Owner)
		if err != nil {
			return result, err
		}
		keys = []string{key}
	}
	raw, err := cache.ExecuteProgram(ctx, e.runtime, cache.Program{ID: Contract, Source: exactProgram, Keys: keys,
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

func (e *Engine) key(scope, logicalPath, owner string) (string, error) {
	marker := "/accounts/" + scope + "/"
	index := strings.Index(logicalPath, "/accounts/")
	if scope == "" || scope == "." || scope == ".." || len(scope) > 256 || strings.ContainsAny(scope, "/\\\x00") ||
		!ownerPattern.MatchString(owner) || len(logicalPath) > 4096 || !strings.HasPrefix(logicalPath, "/") ||
		path.Clean(logicalPath) != logicalPath || index < 0 || !strings.HasPrefix(logicalPath[index:], marker) {
		return "", cache.ErrInvalidArgument
	}
	sum, account := sha256.Sum256([]byte(logicalPath)), sha256.Sum256([]byte(scope))
	return "ogmemory:pathlock:" + e.config.Namespace + ":{" + hex.EncodeToString(account[:]) + "}:" + hex.EncodeToString(sum[:]), nil
}

const BatchContract = "ogmemory.pathlock.refresh_batch.v1"
const MaxRefreshBatch = 64

func (e *Engine) refreshBatch(ctx context.Context, q Request, probe bool) (Result, error) {
	if (!probe && len(q.Leases) == 0) || len(q.Leases) > MaxRefreshBatch || q.Path != "" || q.Owner != "" {
		return Result{}, cache.ErrInvalidArgument
	}
	keys := make([]string, 0, len(q.Leases))
	args := []string{strconv.Itoa(e.config.LeaseMS)}
	seen := make(map[string]bool)
	for _, lease := range q.Leases {
		key, err := e.key(q.Scope, lease.Path, lease.Owner)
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
	raw, err := cache.ExecuteProgram(ctx, e.runtime, cache.Program{ID: BatchContract, Source: refreshBatchProgram, Keys: keys, Args: args})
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

// Process records independently; corrupt state cannot prevent unrelated leases
// from renewing. Each mutation still requires a live matching owner.
const refreshBatchProgram = `
local ttl = tonumber(ARGV[1])
local result = {contract='ogmemory.pathlock.refresh_batch.v1', lease_ms=ttl,
  status=(#KEYS == 0 and 'ready' or 'refreshed')}
if #KEYS == 0 then return cjson.encode(result) end
local clock = redis.call('TIME')
local now = tonumber(clock[1])*1000 + math.floor(tonumber(clock[2])/1000)
local statuses = {}
for i, key in ipairs(KEYS) do
  local raw = redis.pcall('GET', key)
  local status = 'lost'
  if type(raw) == 'table' then
    status = 'error'
  elseif raw then
    local ok, record = pcall(cjson.decode, raw)
    if not ok or type(record) ~= 'table' or type(record.owner) ~= 'string'
      or type(record.expires) ~= 'number' or type(record.retired) ~= 'table'
      or type(record.active) ~= 'boolean' then
      status = 'error'
    elseif record.owner == ARGV[i+1] and record.expires > now then
      record.expires = now+ttl
      local saved = redis.pcall('SET', key, cjson.encode(record))
      status = saved.err and 'error' or (record.active and 'acquired' or 'pending')
    end
  end
  statuses[i] = status
end
result.statuses = statuses
return cjson.encode(result)
`

// Expired records are deliberately retained: the successor needs retired owner
// tokens to revoke their filesystem publication sources before becoming active.
// TIME is evaluated on the authority, not on Python worker clocks.
const exactProgram = `
local op, owner, ttl = ARGV[1], ARGV[2], tonumber(ARGV[3])
local function reply(status, retired)
  local result = {status=status, lease_ms=ttl, contract='ogmemory.pathlock.exact.v1'}
  if retired and #retired > 0 then result.retired=retired end
  return cjson.encode(result)
end
if op == 'probe' then return reply('ready') end
local key = KEYS[1]
local clock = redis.call('TIME')
local now = tonumber(clock[1])*1000 + math.floor(tonumber(clock[2])/1000)
local raw = redis.call('GET', key)
local record = raw and cjson.decode(raw) or nil
if record and (type(record.owner) ~= 'string' or type(record.expires) ~= 'number'
  or type(record.retired) ~= 'table' or type(record.active) ~= 'boolean') then
  return redis.error_reply('invalid pathlock record')
end
local function save() redis.call('SET', key, cjson.encode(record)) end
if op == 'acquire' then
  if record and record.owner == owner and record.expires <= now then return reply('lost') end
  if record and record.owner == owner and record.expires > now then
    return reply(record.active and 'acquired' or 'pending', record.retired)
  end
  if record and record.expires > now then return reply('conflict') end
  local retired = record and record.retired or {}
  if record then table.insert(retired, record.owner) end
  if #retired > 64 then return redis.error_reply('pathlock recovery chain exceeds limit') end
  record = {owner=owner, expires=now+ttl, active=false, retired=retired}
  save()
  return reply('pending', retired)
end
if not record or record.owner ~= owner or record.expires <= now then return reply('lost') end
if op == 'activate' then
  record.active=true; record.retired={}; record.expires=now+ttl; save()
  return reply('acquired')
end
if op == 'refresh' then
  record.expires=now+ttl; save()
  return reply(record.active and 'acquired' or 'pending')
end
if not record.active then return reply('lost') end
if op == 'owned' then return reply('acquired') end
if op == 'release' then redis.call('DEL', key); return reply('released') end
return redis.error_reply('unsupported pathlock operation')
`
