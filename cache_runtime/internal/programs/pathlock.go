// Package programs holds provider-private implementations of versioned operations.
package programs

const PathLockExact = "ogmemory.pathlock.exact.v1"
const PathLockRefreshBatch = "ogmemory.pathlock.refresh_batch.v1"

// RedisSource rejects unregistered IDs without sending anything to Redis.
func RedisSource(id string) (string, bool) {
	switch id {
	case PathLockExact:
		return exactProgram, true
	case PathLockRefreshBatch:
		return refreshBatchProgram, true
	default:
		return "", false
	}
}

// Both entry points use identical validation, expiry and renewal transitions.
const leaseHelpers = `
local function decode_record(raw)
  local ok, record = pcall(cjson.decode, raw)
  if not ok or type(record) ~= 'table' or type(record.owner) ~= 'string'
    or type(record.expires) ~= 'number' or type(record.retired) ~= 'table'
    or type(record.active) ~= 'boolean' then return false, nil end
  return true, record
end
local function live_owner(record, owner, now)
  return record and record.owner == owner and record.expires > now
end
local function renew_record(key, record, now, ttl)
  record.expires = now+ttl
  local saved = redis.pcall('SET', key, cjson.encode(record))
  if type(saved) == 'table' and saved.err then return 'error' end
  return record.active and 'acquired' or 'pending'
end
`

// Process records independently; corrupt state cannot prevent unrelated leases
// from renewing. Each mutation still requires a live matching owner.
const refreshBatchProgram = leaseHelpers + `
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
    local ok, record = decode_record(raw)
    if not ok then
      status = 'error'
    elseif live_owner(record, ARGV[i+1], now) then
      status = renew_record(key, record, now, ttl)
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
const exactProgram = leaseHelpers + `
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
local record = nil
if raw then
  local ok
  ok, record = decode_record(raw)
  if not ok then return redis.error_reply('invalid pathlock record') end
end
local function save() redis.call('SET', key, cjson.encode(record)) end
if op == 'acquire' then
  if record and record.owner == owner and record.expires <= now then return reply('lost') end
  if live_owner(record, owner, now) then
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
if not live_owner(record, owner, now) then return reply('lost') end
if op == 'activate' then
  record.active=true; record.retired={}; record.expires=now+ttl; save()
  return reply('acquired')
end
if op == 'refresh' then
  local status = renew_record(key, record, now, ttl)
  if status == 'error' then return redis.error_reply('pathlock renewal failed') end
  return reply(status)
end
if not record.active then return reply('lost') end
if op == 'owned' then return reply('acquired') end
if op == 'release' then redis.call('DEL', key); return reply('released') end
return redis.error_reply('unsupported pathlock operation')
`
