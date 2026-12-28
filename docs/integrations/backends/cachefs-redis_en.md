# Redis & DynamicProvider (AGFS CacheFS) Integration

[Integrations Hub](../README.md) · [Databases & Backends](README.md) · English | [中文](cachefs-redis.md)

AGFS CacheFS is an opt-in read-caching layer (disabled by default) built on `cache_runtime`, accelerating file and directory reads on single-writer AGFS mounts (LocalFS, S3FS, SQLite-backed SQLFS) via **Redis** or a C ABI v1 **DynamicProvider** shared library.

---

## 1. Prerequisites & Consistency Constraints

- **Single-Writer Ownership**: Each cached mount must be written exclusively through **one AGFS server instance**. Multiple Python HTTP clients may share that instance, but do not run a second embedded AGFS instance or mutate underlying storage directly.
- **Automatic Bypass & Epoch Isolation**: Lock/lease coordination files, open writable handles, and explicit `fresh=true` directory reads bypass cache automatically. When Redis is unavailable, requests fall back to the authoritative backend and resume on a fresh epoch after health probes pass—no `FLUSHDB` required.
- **Inner Plugin Caches**: S3FS and SQLFS disable their internal in-memory caches automatically when wrapped by CacheFS.

---

## 2. Connect to Redis

Add `cache` and `cachefs` blocks to the configuration file passed to `agfs-server -c` (full reference at [`config/agfs/config.reference.yaml`](../../../config/agfs/config.reference.yaml)), keeping existing `server` and `plugins` blocks:

```yaml
cache:
  provider: redis
  command_timeout_ms: 50
  max_inflight: 32
  params:
    mode: standalone
    endpoints: ["redis://127.0.0.1:6379"]
    pool_size: 32
    connect_timeout_ms: 1000
    # password_env: OGMEM_CACHE_REDIS_PASSWORD

cachefs:
  enabled: true
  observe_timing: false
  namespace: ogmemory-prod
  mounts: [/local]
  max_file_size_bytes: 1048576     # max 16 MiB
  max_dir_entries: 4096            # max 65536
  max_dir_encoded_bytes: 4194304   # max 32 MiB
  file_ttl_seconds: 300            # max 86400
  dir_ttl_seconds: 30              # max 86400
  traversal_mode: backend          # backend / cached_traversal
  bypass_prefixes: []
```

### Redis Security & ACLs

- Cached values contain raw file contents; use `rediss://` across network boundaries and isolate deployments with distinct `namespace` values.
- With Redis ACLs enabled, grant only `GETRANGE`, `GET`, `SET`, `DEL`, and `PING` on the dedicated keyspace (reads use bounded `GETRANGE`).

---

## 3. Connect a Custom DynamicProvider (C ABI v1)

Replace the `cache` block with `dynamic`:

```yaml
cache:
  provider: dynamic
  command_timeout_ms: 50
  max_inflight: 32
  params:
    library: /opt/ogmem/providers/libcache_adapter.so
    endpoint: 127.0.0.1:31501
```

Adapter contract:
- Implement `cache_runtime/include/cache_provider_v1.h`, exporting `OV_CACHE_PROVIDER_EXPORT_ENTRY` with `create`, `ping`, `close`, `get`, `set`, and `del`.
- All `params` keys other than `library` are forwarded to `create`. Callbacks must be concurrency-safe, allocate return buffers with the host allocator, and must not embed another Go `c-shared` runtime.
- Library load, ABI validation, or `create` failures reject startup (fail-closed); load only trusted shared libraries.

---

## 4. Build & Native Binding Usage

Build `agfs-server` or the native binding from the repository root (`agfs/go.mod` references the sibling `../cache_runtime` directory):

```bash
go -C agfs build -o /tmp/agfs-server ./cmd/server
go -C agfs build -buildmode=c-shared -o /tmp/libagfsbinding.so ./cmd/pybinding
```

- **HTTP clients** connect directly to the CacheFS-enabled `agfs-server` with no client-side library changes.
- **Native binding callers** invoke `AGFS_ConfigureCache(config_json)` (top-level `cache`, `cachefs`, `pathlock`) before mounting, inspect stats with `AGFS_CacheStats()`, release returned strings with `AGFS_FreeString`, and call `AGFS_Shutdown()` once from the process owner before exit.
- **Automatic Native Client Wiring**: oGMemory's native client reads `agfs.native_config` and configures consumers automatically before mounting whenever `cachefs.enabled: true` or `pathlock.backend: cache` (enabled independently). Enabling CacheFS alone does not require the `AGFS_PathLock` symbol and does not activate cache path locking; clients sharing identical settings reuse the initial configuration, explicit conflicts raise an error, and mount-only clients omitting `cache` / `cachefs` / `pathlock` neither reconfigure active consumers nor disable process-level caching.

---

## 5. Observability & Rollback

Inspect per-mount counters (`Hits`, `Misses`, `Bypasses`, `Failures`, `Fills`, `Coalesced`, `Epochs`):

```bash
curl -fsS http://127.0.0.1:1833/api/v1/cachefs/stats
```

The HTTP/native JSON surface also exposes aggregate observations without paths, tenant identifiers, or file contents:

| Field | Meaning |
| --- | --- |
| `TimingEnabled` | Whether timing is enabled; defaults to false. Zero Ns fields then mean timing was not collected. |
| `BypassWriterActive` | Mount-wide bypass while a writable stream or handle is open. |
| `BypassDisabled` | Caching disabled, including the conservative policy for multiple LocalFS mounts. |
| `BypassUnavailable` | Provider failure or an uncertain write result. |
| `BypassPolicyMandatory` / `BypassPolicyDefault` / `BypassUser` | Mandatory/default policies, user rules, or an explicit fresh directory read. |
| `BypassIneligible` | Path, capability, alias, or in-flight capacity does not permit caching. |
| `ReadLockCalls` / `ReadLockWaitNs` | Operation-lock attempts and cumulative acquisition time for Read, ReadDir, and ReadDirFresh, including range reads. |
| `MutationLockCalls` / `MutationLockWaitNs` | Operation-lock attempts and cumulative acquisition time for mutations and writer/handle activation. |
| `BackendReadCalls` / `BackendReadNs` | Actual full-file and directory backend reads, including errors, fresh reads, and unshared follower reads; excludes range reads, Stat, and streamed content. |

Bypass reasons are mutually exclusive, in this priority order: disabled, active writer, unavailable, path eligibility, policy, capability/alias, and capacity. Their sum matches `Bypasses`. Oversized objects, range reads, and Stat retain their existing counting rules and do not necessarily count as bypasses. Counters are always collected. To collect timing, set `cachefs.observe_timing: true` in AGFS configuration and restart; `TimingEnabled=true` confirms collection. Ns fields are cumulative monotonic-clock nanoseconds, including lock acquisition overhead. Counter deltas after calls drain can yield means, but cumulative totals cannot yield p95/p99. Fields are read atomically and independently, so a snapshot is not transactional. Internal shutdown and recovery locks are excluded.

**Rollback**: Set `cachefs.enabled: false` and restart AGFS. Persisted file layout is unaffected and no Redis flush is needed.

---

## 6. Optional Cache-Backed PathLock (`pathlock.backend: cache`)

AGFS resource mutation locks default to the filesystem lock (`filesystem`), and can optionally use `cache_runtime` independently of `cachefs.enabled` (HTTP clients call `/api/v1/pathlocks`; native clients share `libagfsbinding`):

1. Set `pathlock.backend: cache` in `config/ogmem.yaml` (or `OGMEM_PATHLOCK_BACKEND=cache`).
2. Add the `pathlock` section to the AGFS config (`config/agfs/config.reference.yaml`), sharing the same `cache` block and connection pool:

```yaml
pathlock:
  backend: cache
  namespace: ogmemory-prod   # Deployment-unique [A-Za-z0-9_-]
  lease_ms: 60000            # Default 60000, allowed range 1000–300000
```

- **Redis Durability Requirements**: Standalone mode only; startup validates `maxmemory-policy=noeviction`, `appendonly=yes`, and `appendfsync=always`. Do not point PathLock at an evicting, non-durable cache instance.
- **DynamicProvider Requirements**: Must implement the C ABI v1 `execute_script` slot supporting `ogmemory.pathlock.exact.v1` and `ogmemory.pathlock.refresh_batch.v1` and pass startup `probe`.
- **Uniform Cutover**: All writers sharing a store must use the same `backend`, `namespace`, and coordination instance; stop and drain all writers before switching.

See [Storage, Cache & Migration Architecture](../../architecture/storage-and-cache.md) for protocol invariants and batched lease renewal details.
