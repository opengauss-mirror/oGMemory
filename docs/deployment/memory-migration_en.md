# Memory Import & Export Guide

[Deployment Hub](README.md) · English | [中文](memory-migration.md)

Migrate persisted memories between machines using a unified archive package across all four AGFS/SQL storage transitions (AGFS→AGFS, AGFS→SQL, SQL→AGFS, SQL→SQL). The target restores data using its own configuration and rebuilds vector, lexical, and relation indexes. See [System Design](../architecture/README.md) for data scope and architecture, and [Production Operations Guide](deployment_operations_guide_en.md) for routine backups and upgrades.

---

## Export from the Running Service

All HTTP, MCP, and standalone indexing processes for the instance must use the same persistent `storage.migration_workspace`. Configure the ROOT API key and, when exporting local attachments, set `storage.migration_asset_root`. Set `OGMEM_ROOT_API_KEY` in the administrator's environment, then run:

```bash
ogmem migration --base-url http://127.0.0.1:8090 export --output ./ogmemory-snapshot.tar.gz
```

Set `storage.migration_export_directory` to a writable server directory for completed exports. The default is the migration workspace’s `jobs` subdirectory. Mount a host directory there for container deployments. The page shows the server path and also offers a browser download. Source snapshots may pause content writes for up to 300 seconds by default. For larger instances, increase `storage.migration_snapshot_timeout_seconds` during a quiet period. Writes resume once the snapshot is fixed.

The service briefly pauses writes to persisted business content while capturing the snapshot. Reads continue, and writes resume before the archive is compressed and published. If the export process exits unexpectedly, a surviving or restarted service participant identifies the interrupted job and reopens writes. Use `ogmem migration status <job-id>` to check progress. The CLI downloads only completed exports and verifies their checksum.

Allow pending business operations such as Agent memory extraction to finish before retrying a rejected export. With AGFS, the snapshot also pauses persistence of session state so it cannot read partially written extraction state.

---

## Import into the Running Target Service

Online import supports empty and populated targets. Ordinary memories support AGFS and SQL content conversion in both directions. Online imports can switch between persistent openGauss, Chroma and Milvus vector backends and rebuild the index with the target model. SQL content can move between PostgreSQL and openGauss in either direction, subject to the constraints of each deployment. You can change models. The target rebuilds affected indexes with its own configuration. Export older packages again if they lack a source environment descriptor.

Shared spaces migrate as a group into an empty business target with shared spaces enabled, compatible content and SQL backends and schema, active target identities and valid source grants. Preflight reports the counts and skip reason. Changes to the selection require another preflight. Ordinary memories can still migrate unless their evidence depends on skipped shared content. Imported active rules are paused. The existing empty-target offline workflow follows below.

Online preflight and import reject targets with a standalone SQLite lexical projection. AGFS vector-free retrieval can rebuild its full-text cache after import.

For Chroma targets, online preflight and import require `chromadb>=1.5.2` on the target service to read the collection dimension and release client caches during maintenance. From the project directory, install the extra with `pip install ".[chroma-migration]"`.

Set `OGMEM_ROOT_API_KEY` in your administrator environment and use the target service URL.

```bash
ogmem migration --base-url http://target:8090 preflight memories.tar.gz
ogmem migration --base-url http://target:8090 import --preflight-id <preflight-job-id> --yes
ogmem migration --base-url http://target:8090 status <import-job-id>
ogmem migration --base-url http://target:8090 recover <interrupted-import-job-id> --yes
```

Preflight reports new, duplicate and conflicting records. Import rechecks the package and target, then backs up the target, merges data and verifies affected indexes while business reads and writes are paused. Business access resumes after participants confirm refresh. If local waiting times out or is interrupted, query the original job. Use the original import job ID for recovery. A target with an unresolved backend write remains isolated.

When using the openGauss vector backend, verify that the target environment can write to an HNSW cosine index before migrating. On an x86 host without AVX-512DQ/VL, openGauss 7.0.0-RC3 (`01b7e318`) and 7.0.0 Lite (`2397a86f`) reproduced an illegal instruction during these writes. Use a database build or runtime environment compatible with the target CPU.

---

## 1. Preparation

1. On each machine that needs to run the offline migration service, allow in-flight writes, archives, and flushes to finish, then stop the business HTTP, MCP, management gateway, and background worker processes (including `IndexService` and `ogmem bot worker`). Stop source services for an offline export and target services for an offline import.
2. Prepare an **empty** target canonical store and persistent vector database, and configure target models. Every path component of AGFS nodes and archives is capped at **255 UTF-8 bytes** (verified during preflight and import). Existing vector tables or collections must match the target embedding dimension; the in-memory `memory` vector backend cannot be used as an import target.
3. Configure target identity and access control. Migration preserves account, user, and agent identifiers, but **never copies credentials or database connection strings**.
4. Full-instance SQL migration requires a role that bypasses tenant RLS: PostgreSQL `superuser` or openGauss `SYSADMIN`. For target database requirements, see the [openGauss version matrix](../OGMEMORY_ENV_en.md#opengauss-700-version-matrix--empty-db-acceptance).

The archive includes data only up to the snapshot. For a full cutover, stop source business writes before taking the final snapshot and keep them stopped until target verification and the client cutover are complete.

---

## 2. Launch the Offline Migration Service

Start the offline migration service with the local configuration file on each machine that needs it:

```bash
ogmem migration \
  --config /path/to/ogmem.yaml \
  --workspace /path/to/migration-work \
  --maintenance-confirmed
```

### CLI Flags

| Flag | Default | Required | Description |
| --- | --- | --- | --- |
| `--config` | — | **Yes** | Path to the source or target `ogmem.yaml` |
| `--workspace` | — | **Yes** | Private workspace directory outside business data (created with mode `0700` and protected by `process.lock`) |
| `--maintenance-confirmed` | `false` | **Yes** | Explicit confirmation that all business writers have been stopped (this flag does not stop running processes) |
| `--asset-root` | None | No | Allowed source local attachment root / durable target attachment directory |
| `--max-upload-mib` | `10240` | No | Maximum uploaded archive size in MiB (valid range `1`–`10240`) |
| `--host` | `127.0.0.1` | No | Bind address (keep loopback and forward remotely via SSH tunnel) |
| `--port` | `8091` | No | Listening port (shares default `:8091` with MCP and `server.management_app`; stop business services first or pick another free port) |

Default URL: `http://127.0.0.1:8091` (`/` or `/memory-viewer/migration`). Authentication requires `auth.root_api_key` or `OGMEM_MIGRATION_API_KEY`; **anonymous access is forbidden, account Admin keys cannot substitute**, and non-GET requests enforce same-origin validation.

You can also use the official CLI. This example runs the source on port 8091 and the empty target on port 8092. Set `OGMEM_ROOT_API_KEY` to the corresponding service key for each command, or select a variable with `--api-key-env`.

```bash
ogmem migration --offline --base-url http://127.0.0.1:8091 --maintenance-confirmed export --output memories.tar.gz
ogmem migration --offline --base-url http://127.0.0.1:8092 --maintenance-confirmed preflight memories.tar.gz
ogmem migration --offline --base-url http://127.0.0.1:8092 import --preflight-id <PREFLIGHT_ID> --yes
```

Use the preflight JSON’s `id` for import. The offline service assigns task IDs. Look up a task with `ogmem migration --offline --base-url ... status <TASK_ID>`. Offline import requires an empty target. The `--request-id` option and `recover` command apply to the online service.

The Import/Export page in the standard Memory Viewer accepts a ROOT key directly, including in a fresh session during maintenance. It supports online export, upload, preflight, import, job status and recovery. For browser downloads the server verifies a temporary copy in the migration jobs directory. Allow disk space for one archive per concurrent download. The page also links to the offline setup instructions. Migration mode intentionally never imports `MemoryService` and exposes only the migration UI and `/api/migration/*` endpoints.

---

## 3. Export, Preflight, and Import Workflow

1. **Export on Source**: Open the source migration page, click **Start Export**, and download the resulting `.ogmem.tar.gz` archive once complete.
2. **Upload & Preflight on Target**: Open the target migration page, select the archive, and click **Upload & Preflight**. Review differences in models, embedding dimensions, canonical storage, and vector backends, and resolve any reported issues. Import cannot start without a passing preflight for the exact uploaded artifact.
3. **Import & Rebuild Indexes**: Click **Start Import**. The server re-validates the archive, empty target, and model config, restores memory records, and rebuilds vector, lexical, and relation indexes. Source descriptors never overwrite target configuration; changing embedding models may alter retrieval ranking.
4. **Cut Over**: After verification succeeds, stop the migration process, start normal target business services with the exact same index configuration, verify read/search/attachment access, and cut over clients.

Closing the browser tab does not cancel a running job; refresh to resume tracking progress. On failure, look up the job ID in server logs for sanitized diagnostics, phase, and stack frames. Interrupted jobs are marked `failed` (`phase=interrupted`) and never auto-resume; if partial writes occurred on the target, inspect and clean the isolated target before retrying. If the source resumes accepting writes, re-export before migrating again.

---

## 4. Local Attachments (`--asset-root`)

Nodes may reference local attachments via `source_path`, `blob_path`, `media_path`, `image_path`, `video_path`, and `audio_path`. Append the flag on both source and target:

```bash
--asset-root /path/to/persistent-assets
```

- The source reads regular files inside this directory only, resolving relative paths against it.
- Attachments are deduplicated by content digest. The target restores file bytes and updates the declared attachment path fields while leaving historical path strings inside memory body text unchanged.
- The target asset directory must be durable and mounted/accessible to normal business services.

---

## 5. Maintenance Coordination & Target Backup/Recovery

> The maintenance coordination and target backup/recovery foundation protects live maintenance windows and enables verified rollback after failed target mutations (see [System Design](../architecture/README.md) for protocol details).

### 5.1 Maintenance Coordination & Write Admission Barrier

- **Durable Workspace State**: Workspace SQLite persists maintenance jobs, active business operations, and `Participant` process states (`pause`, `refresh`, `resume` callbacks).
- **Source Write Admission Barrier**: During export snapshots, `content_scope()` pauses persistent migration-content writes and drains in-flight content mutations while allowing reads (`scope()`) and runtime-only writes (`OperationKind.RUNTIME_WRITE`).
- **Target Isolation & Participant Refresh**: During target import or recovery, all business reads and writes are blocked; `wait_drained()` verifies in-flight operations have drained and participants have acknowledged pause before mutating the target. Target access reopens only after the executor confirms completion and every participant confirms refresh.

### 5.2 Target Backup, Verification & Recovery Guardrails

Once the target is drained and paused, the executor captures a scoped recovery backup under `execution_lock()` covering selected SQL tables, AGFS directories, file attachments, and vector indexes — staging into a sibling directory and publishing durably before recording the manifest digest:

| Component / Platform | Format Version & Guardrails |
| --- | --- |
| **SQL Backup & SQL Vector Recovery** | Uses **SQL COPY format v3**, preserving only rows of explicitly selected tables with fixed date format, timezone, and float precision, while validating database cluster identity, connection endpoint, encoding, table identity, and sequence state. SQL vector backup uses table-level COPY preserving physical columns (including legacy nulls); older logical-record SQL vector backups are rejected at preflight. |
| **Chroma Vector Backup** | Uses **Chroma format v2**, verifying raw document presence, physical URIs, and metadata replayability during capture; recovery preflight rejects backups lacking this marker. |
| **AGFS Recovery (Linux `localfs`)** | Requires Linux `localfs` to expose the recovery root parent's real path, file identity, and mode read/write; recovery writes file content first, then restores and validates permissions bottom-up from child directories to the root. **AGFS HTTP single-file recovery is capped at `8 MiB`** (Native AGFS uses chunked writes within overall backup size limits). Capture rejects `setuid`, `setgid`, and `sticky` mode bits on local attachments and Linux `localfs`. |
| **Windows Limitation** | **Durable backup-set publication and takeover registration are not yet supported on Windows.** |
| **Interruption & Takeover** | If recovery is interrupted, the target remains isolated under maintenance. A takeover process under the same `execution_lock()` validates the maintenance run's unique identifier and manifest digest and preflights all components before adopting or replaying recovery (backups from different maintenance runs cannot cross-adopt even with the same task ID). |

---

## 6. Usage Limits & Quotas

- **Empty target only**: Does not merge or overwrite existing data. Active sessions, queues, locks, legacy write receipts, and workspace sync state are not included in the archive.
- **Unsupported dependencies rejected**: Scene state, heterogeneous graphs, skill candidates, and external trace/tool evidence dependencies are rejected. SQL targets require relation endpoints to match node or archive URIs verbatim (including trailing slashes); with SQL graph indexing enabled, endpoints must resolve to node records (provenance archive references are exempt).
- **Strict archive validation**: Accepts only gzip / USTAR packages produced by this tool. Corrupted archives, unsupported extended headers, missing dependencies, and non-empty targets fail immediately.
- **Hard size limits**:
  - Default uploaded & unpacked archive limit: **`10 GiB`** (lower upload cap via `--max-upload-mib`)
  - Single attachment or JSONL dataset member limit: **`8 GiB - 1` bytes**
  - Single JSONL record limit: **`16 MiB`**
  - AGFS node/archive path component limit: **`255` UTF-8 bytes**
  - Provision enough free disk space in `--workspace` and target storage for the uploaded archive, unpacked staging, manifests, and attachments.

---

## Related Guides

- [System Design](../architecture/README.md)
- [Deployment & Operations Hub](README.md)
- [Production Operations Guide](deployment_operations_guide_en.md)
- [System Design (Offline Migration & Coordination Protocol)](../architecture/README.md)
