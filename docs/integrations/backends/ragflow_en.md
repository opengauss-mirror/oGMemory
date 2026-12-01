# RAGFlow External Knowledge Base Integration

[Integrations Hub](../README.md) · [Databases & Backends](README.md) · English | [中文](ragflow.md)

oGMemory integrates with an external **RAGFlow** deployment through the `DocumentBackend` abstraction, providing tenant-isolated personal and shared knowledge bases, per-member read/write ACLs, document upload/replace/download, and chunk retrieval while keeping RAGFlow credentials server-side.

---

## 1. Configure `knowledge_base`

Enable `external` mode with the `ragflow` provider in `config/ogmem.yaml`:

```yaml
knowledge_base:
  mode: external
  external:
    provider: ragflow
    base_url: "https://ragflow.example.com"
    # Optional: bind specific tenants to existing private RAGFlow dataset IDs
    # account_namespaces:
    #   acme: "private-dataset-id"
```

Inject credentials and optional overrides via environment variables:

| Environment Variable | Required | Description |
| --- | :---: | --- |
| `OGMEM_KNOWLEDGE_BASE_MODE` | No | Set to `external` to enable external KBs (default `local` currently returns HTTP `503`) |
| `OGMEM_KNOWLEDGE_BASE_EXTERNAL_PROVIDER` | No | External KB provider (`ragflow`) |
| `OGMEM_KNOWLEDGE_BASE_EXTERNAL_BASE_URL` | Yes | RAGFlow service base URL (use HTTPS in production) |
| `OGMEM_KNOWLEDGE_BASE_EXTERNAL_REQUEST_TIMEOUT_SECONDS` | No | Positive HTTP request timeout in seconds (default `10.0`) |
| `OGMEM_KNOWLEDGE_BASE_EXTERNAL_API_KEY` | Yes | Server-side RAGFlow API key |
| `OGMEM_KNOWLEDGE_BASE_EXTERNAL_ACCOUNT_NAMESPACES` | No | JSON map from `account_id` to dataset namespace |

> **Runtime Boundary**: `knowledge_base.mode` selects one deployment-wide document backend. `local` mode currently returns HTTP `503`; configure `external` for active document management.

---

## 2. Access Control & Document Lifecycle

- **Personal (`private`) vs. Shared (`shared`) Knowledge Bases**:
  - Personal KBs are owned by a single user and readable/writable only by that owner.
  - Shared KBs are tenant-scoped with explicit `read` / `write` member grants bound to `user_generation` (re-created usernames require fresh grants).
- **Stable Resource URIs & Atomic Replacement**:
  - Every document receives a stable URI: `ctx://{account_id}/resources/doc-{resource_id.hex}`.
  - `PUT /api/v1/resources/documents/{id}` preserves the URI: it uploads and triggers parsing for the new file in RAGFlow, atomically swaps the active binding via SQL CAS, and cleans up the retired remote document asynchronously.

---

## 3. Core HTTP Endpoints

All endpoints use standard oGMemory multi-tenant authentication headers (see [HTTP REST API Reference](../apis/http-rest_en.md)):

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` / `POST` | `/api/v1/knowledge-bases` | List accessible KBs / create a personal or shared KB |
| `PATCH` / `DELETE` | `/api/v1/knowledge-bases/{kb_id}` | Rename or delete an empty KB |
| `GET` / `PUT` / `DELETE` | `/api/v1/knowledge-bases/{kb_id}/members` | Inspect, grant, or revoke shared-KB `read`/`write` ACLs |
| `GET` / `POST` | `/api/v1/resources/documents` | Paginate documents (optional `?knowledge_base_id=<uuid>`) / upload |
| `GET` / `PUT` / `DELETE` | `/api/v1/resources/documents/{id}` | Check parse status / CAS-replace in place / delete |
| `GET` | `/api/v1/resources/documents/{id}/download` | Authenticated download proxy |
| `POST` | `/api/v1/resources/documents/search` | Search within authorized KBs and return chunks mapped to `DocumentResource.uri` |

Manage knowledge bases visually at **`/memory-viewer/#knowledge`** (see [Features & User Experience Guide](../../features_en.md)).

---

## 4. End-to-End Smoke Verification

Run the built-in live smoke script to verify upload, parse polling, replacement, download, and search against a real RAGFlow instance:

```bash
python tests/e2e/run_resource_ragflow_smoke.py
```

See [E2E Testing & Evaluation Guide](../../testing/README.md) for prerequisites and [Knowledge Base & Code Architecture](../../architecture/knowledge-and-code.md) for internal design details.
