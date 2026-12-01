# OpenClaw + oGMemory Context Engine Source Deployment Guide

[Deployment Hub](README.md) · English | [中文](openclaw_context_engine_quickstart_zh.md)

> For containerized setups, see [Docker Build & Deployment Guide](docker_deployment_guide_en.md).

This tutorial walks through running OpenClaw and oGMemory directly from source on a Linux server without Docker.

Runtime layout:

```text
OpenClaw Gateway :18789
        |
        | og-memory-context-engine plugin
        | compose / after_turn / compact
        v
oGMemory HTTP :8090
        |
        +-- AGFS :1833        Memory bodies
        +-- IndexService      Async indexing
        +-- Chroma            Local persistent vector store
```

Recommended environment:

- OpenClaw `2026.6.9` (matching `docker/Dockerfile.openclaw`);
- oGMemory source repository (`https://gitcode.com/opengauss/oGMemory`);
- Python 3.11+;
- Go 1.22+;
- Local Chroma vector store;
- Local AGFS file storage;
- OpenAI-compatible LLM and Embedding endpoints.

In this configuration, OpenClaw listens only on loopback, while the source launcher binds ContextEngine to `0.0.0.0:8090` and AGFS to `:1833` on all interfaces. Before starting, block external access to ports `8090` and `1833` using cloud security groups or the host firewall. For remote access, use an SSH tunnel instead of exposing `18789`, `8090`, or `1833` directly.

## 1. Start OpenClaw

### 1.1 Install OpenClaw

The official OpenClaw installer provisions a compatible Node.js runtime (currently Node `22.22.3+`, `24.15+`, or `25.9+`).

Install the recommended OpenClaw version:

```bash
curl -fsSL --proto '=https' --tlsv1.2 https://openclaw.ai/install.sh \
  | bash -s -- --version 2026.6.9 --no-onboard
```

Verify the installation:

```bash
openclaw --version
node --version
```

Official OpenClaw references:

- [Installation](https://docs.openclaw.ai/install)
- [Gateway Operations](https://docs.openclaw.ai/gateway)

### 1.2 Initialize Model and Gateway

Run the interactive onboarding wizard:

```bash
openclaw onboard --install-daemon
```

Inside the wizard:

1. Select an LLM Provider;
2. Enter your API Key;
3. Choose an available model;
4. Install the Linux systemd user service.

On headless Linux servers, enable lingering so the user service stays running after logout:

```bash
sudo loginctl enable-linger "$(whoami)"
```

### 1.3 Verify OpenClaw

```bash
openclaw doctor
openclaw gateway status --deep --require-rpc
openclaw status
```

A healthy status output includes at least:

```text
Runtime: running
Connectivity probe: ok
```

Follow gateway logs:

```bash
openclaw logs --follow
```

At this point OpenClaw is running standalone and is not yet wired to oGMemory.

## 2. Start oGMemory

This chapter compiles AGFS from source and launches ContextEngine and IndexService using AGFS + Chroma, with no PostgreSQL or openGauss dependency.

### 2.1 Check Environment

```bash
git --version
python3 --version
go version
make --version
```

Minimum versions:

```text
Python 3.11+
Go 1.22+
```

On Ubuntu / Debian, install required build tools:

```bash
sudo apt-get update
sudo apt-get install -y git curl make build-essential python3-venv python3-dev
```

If the system default Python is older than 3.11, install Python 3.11+ via OS packages, `pyenv`, or another managed toolchain before continuing.

Confirm ports are free:

```bash
sudo ss -lntp | grep -E ':(1833|8090|18789)\b' || true
```

### 2.2 Clone the Repository

```bash
mkdir -p "$HOME/src"
cd "$HOME/src"
git clone https://gitcode.com/opengauss/oGMemory.git
cd oGMemory
```

Run all subsequent commands from the repository root:

```bash
cd "$HOME/src/oGMemory"
export OGMEM_REPO="$PWD"
```

### 2.3 Install Python Dependencies

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[chroma]"
```

Verify the CLI:

```bash
ogmem --version
ogmem --help
```

### 2.4 Build AGFS

```bash
make -C agfs build
test -x agfs/build/agfs-server
agfs/build/agfs-server --help | head
```

Compiled binary output:

```text
agfs/build/agfs-server
```

### 2.5 Configure oGMemory

Copy the templates and restrict permissions:

```bash
cp config/env.example config/.env
cp config/ogmem.reference.yaml config/ogmem.yaml
chmod 600 config/.env config/ogmem.yaml
```

Edit `config/.env`:

```bash
vi config/.env
```

The example below uses an OpenAI-compatible endpoint. Replace placeholder values with real credentials:

```dotenv
CONTEXTENGINE_PROVIDER=openai
OGMEM_API_KEY=REPLACE_WITH_REAL_KEY
OGMEM_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
OGMEM_LLM_MODEL=qwen-plus

EMBEDDING_PROVIDER=openai
OGMEM_EMBEDDING_MODEL=text-embedding-v3

VECTOR_DB_TYPE=chroma
CHROMA_PERSIST_DIR=.ogmem_data/chroma

AGFS_BASE_URL=http://127.0.0.1:1833
AGFS_DATA_DIR=.ogmem_data/agfs
OGMEM_HTTP_PORT=8090
```

`CONTEXTENGINE_PROVIDER` must remain `openai` even when calling DashScope, Zhipu, or another OpenAI-compatible provider; provider specifics are expressed through `OGMEM_BASE_URL`, model name, and API key.

Edit `config/ogmem.yaml`. Recommended starter settings for first-time verification:

```yaml
llm:
  provider: openai
  api_key: null
  base_url: null
  model: null
  temperature: 0.1
  max_tokens: 4096
  json_mode: false

embedding:
  provider: openai
  model: null
  base_url: null
  api_key: null
  multimodal: false

vector_db:
  type: chroma
  chroma_persist_dir: ".ogmem_data/chroma"
  chroma_collection: "contextengine"
  dimension: 1024

service:
  http_port: 8090
  workers: 2

storage:
  backend: agfs

paths:
  data_root: .ogmem_data

agfs:
  base_url: "http://127.0.0.1:1833"
  mount_prefix: "/local/plugin"

index:
  interval: 5
  workers: 1

identity:
  account_id: "acct-demo"
  user_id: "u-alice"
  agent_id: "main"

auth:
  role_control_enabled: false

memory:
  after_turn_threshold: 1
  # extraction:
  #   mode: lazy
  prefetch_enabled: true
  prefetch_top_k: 5
```

`role_control_enabled: false` is appropriate only on a single-machine verification host where ports `8090` and `1833` are blocked by firewall/security group; do not use it on a network-accessible server.

Key notes:

- `null` in YAML delegates to the corresponding value in `config/.env`;
- `storage.backend: agfs` avoids a PostgreSQL/openGauss dependency;
- `vector_db.type: chroma` provides local persistent vector search;
- `dimension` must match the embedding model's actual output dimension (`1024` for `text-embedding-v3`);
- `after_turn_threshold: 1` lets you observe memory writes immediately during the tutorial; raise it to the default `400` (or tune for cost) in production;
- Source deployments default to **Fast** extraction (`memory.extraction.mode: fast`). Set `memory.extraction.mode` to `eager` or `lazy` if needed.

Inspect the resolved configuration (secrets are masked):

```bash
ogmem config show
```

### 2.6 Start oGMemory

Start AGFS and ContextEngine:

```bash
ogmem start local -d
```

Start the asynchronous indexing service:

```bash
ogmem start index -d
```

Verify service health:

```bash
ogmem status
curl -fsS http://127.0.0.1:1833/api/v1/health
curl -fsS http://127.0.0.1:8090/api/v1/health
```

Confirm all three processes are running:

```bash
for f in .ogmem_data/agfs.pid .ogmem_data/ce.pid .ogmem_data/index.pid; do
  printf '%s: ' "$f"
  ps -p "$(cat "$f")" -o pid=,cmd=
done
```

Inspect logs:

```bash
tail -n 100 .ogmem_data/logs/agfs.log
tail -n 100 .ogmem_data/logs/context_engine.log
tail -n 100 .ogmem_data/logs/index.log
```

Stop all local processes:

```bash
ogmem stop local
```

`ogmem stop local` stops AGFS, ContextEngine, and IndexService.

## 3. Connect OpenClaw to oGMemory

### 3.1 Install the Local Context Engine Plugin

Confirm oGMemory is healthy:

```bash
curl -fsS http://127.0.0.1:8090/api/v1/health
```

Run plugin tests and copy the plugin into OpenClaw's extensions directory:

```bash
cd "$OGMEM_REPO"
npm test --prefix plugins/openclaw

export OGMEM_PLUGIN_DST="$HOME/.openclaw/extensions/og-memory-context-engine"
mkdir -p "$OGMEM_PLUGIN_DST"
cp -a "$OGMEM_REPO/plugins/openclaw/." "$OGMEM_PLUGIN_DST/"
```

OpenClaw `2026.6.9` does not permit combining `plugins install --link` with the current plugin's hook metadata, so this tutorial copies into the extensions directory just like the container image does. After editing plugin source, re-run `cp -a` and restart the Gateway.

### 3.2 Configure the Context Engine Slot

Back up your existing OpenClaw configuration:

```bash
cp "$HOME/.openclaw/openclaw.json" \
  "$HOME/.openclaw/openclaw.json.bak.$(date +%Y%m%d-%H%M%S)"
```

Run the script below to merge oGMemory plugin and Responses API settings without overwriting the model configuration created by `openclaw onboard`:

```bash
python3 - <<'PY'
import json
import secrets
from pathlib import Path

p = Path.home() / ".openclaw" / "openclaw.json"
cfg = json.loads(p.read_text(encoding="utf-8"))

gateway = cfg.setdefault("gateway", {})
gateway.setdefault("mode", "local")
gateway["bind"] = "loopback"
gateway.setdefault("port", 18789)
gateway.setdefault("auth", {}).setdefault("token", secrets.token_hex(32))
gateway.setdefault("http", {}).setdefault("endpoints", {}).setdefault(
    "responses", {}
)["enabled"] = True

plugins = cfg.setdefault("plugins", {})
allowed = plugins.setdefault("allow", [])
if "og-memory-context-engine" not in allowed:
    allowed.append("og-memory-context-engine")
plugins.setdefault("slots", {})["contextEngine"] = "og-memory-context-engine"
entries = plugins.setdefault("entries", {})
entries["og-memory-context-engine"] = {
    "enabled": True,
    "hooks": {"allowConversationAccess": True},
    "config": {
        "mode": "remote",
        "memoryApiBaseUrl": "http://127.0.0.1:8090",
        "accountId": "acct-demo",
        "userId": "u-alice",
        "agentId": "main",
        "prefetchEnabled": True,
        "prefetchTopK": 5,
        "compactTakeoverEnabled": True,
        "summaryMaxChars": 4000,
        "shortTermIndexMode": "sync"
    }
}
entries.setdefault("memory-core", {})["enabled"] = False

p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(p)
PY
```

The resulting configuration must include:

```json
{
  "plugins": {
    "allow": [
      "og-memory-context-engine"
    ],
    "slots": {
      "contextEngine": "og-memory-context-engine"
    },
    "entries": {
      "og-memory-context-engine": {
        "enabled": true,
        "config": {
          "mode": "remote",
          "memoryApiBaseUrl": "http://127.0.0.1:8090"
        }
      },
      "memory-core": {
        "enabled": false
      }
    }
  }
}
```

### 3.3 Restart and Inspect

```bash
openclaw doctor
openclaw gateway restart
openclaw gateway status --deep --require-rpc
openclaw plugins list --enabled
openclaw plugins inspect og-memory-context-engine --runtime --json
```

Inspect Gateway logs:

```bash
openclaw logs --follow
```

Startup logs should show lines similar to:

```text
og-memory: remote mode — verifying service connectivity...
og-memory: remote services verified
```

Confirm the active plugin slot:

```bash
python3 - <<'PY'
import json
from pathlib import Path

cfg = json.loads((Path.home() / ".openclaw/openclaw.json").read_text())
print("slot:", cfg["plugins"]["slots"]["contextEngine"])
print("plugin:", cfg["plugins"]["entries"]["og-memory-context-engine"])
print("memory-core:", cfg["plugins"]["entries"].get("memory-core"))
PY
```

Expected output:

```text
slot: og-memory-context-engine
memory-core: {'enabled': False}
```

At this stage, plugin registration and connectivity are confirmed. Chapter 4 verifies end-to-end persistence, indexing, and cross-session recall.

## 4. Verify End-to-End Memory Recall

### 4.1 Prepare Test Identity and Token

Keep the OpenClaw Agent ID set to `main`; do not pass unrelated oGMemory Agent IDs in `X-OpenClaw-Agent-ID`.

Because the `user` field in the Responses API request body is not forwarded to the Context Engine `userId`, this test uses the plugin's `[ogmem-user: ...]` marker so writes, index polling, and cross-session reads share the exact same user scope.

```bash
export OGMEM_SMOKE_USER="source-smoke-$(date +%s)"
export OGMEM_WRITE_SESSION="ogmem-write-$OGMEM_SMOKE_USER"
export OGMEM_READ_SESSION="ogmem-read-$OGMEM_SMOKE_USER"

export OPENCLAW_GATEWAY_TOKEN="$(python3 - <<'PY'
import json
from pathlib import Path
cfg = json.loads((Path.home() / ".openclaw/openclaw.json").read_text())
print(cfg["gateway"]["auth"]["token"])
PY
)"
```

### 4.2 Write a Recognizable Memory

```bash
curl -fsS -X POST http://127.0.0.1:18789/v1/responses \
  -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $OPENCLAW_GATEWAY_TOKEN" \
  -H 'X-OpenClaw-Agent-ID: main' \
  -H "X-OpenClaw-Session-Key: $OGMEM_WRITE_SESSION" \
  -d "{
    \"model\": \"openclaw\",
    \"input\": \"[ogmem-user: $OGMEM_SMOKE_USER] Please remember this long-term preference: my test project codename is Seagull-827 and my preferred release window is Thursdays at 9 PM. Reply only with Acknowledged.\",
    \"stream\": false
  }" | tee /tmp/ogmem-write-response.json
```

Verify OpenClaw invoked the Context Engine:

```bash
openclaw logs --follow
```

Look for:

```text
[og-memory] assemble ...
[og-memory] compose result ...
[og-memory] afterTurn called ...
```

`assemble/compose` runs before inference; `afterTurn` runs after inference. Confirm `userId` in the `afterTurn` log matches `$OGMEM_SMOKE_USER` (not `(none)`).

### 4.3 Wait for Indexing to Complete

In the oGMemory repository directory:

```bash
cd "$OGMEM_REPO"
tail -f .ogmem_data/logs/context_engine.log .ogmem_data/logs/index.log
```

Or poll `compose` for up to 120 seconds:

```bash
for i in $(seq 1 60); do
  BODY="$(curl -fsS -X POST http://127.0.0.1:8090/api/v1/compose \
    -H 'Content-Type: application/json' \
    -d "{
      \"accountId\": \"acct-demo\",
      \"userId\": \"$OGMEM_SMOKE_USER\",
      \"agentId\": \"main\",
      \"sessionId\": \"index-probe-$OGMEM_SMOKE_USER\",
      \"prompt\": \"What are my test project codename and preferred release window?\",
      \"messages\": []
    }")"

  if printf '%s' "$BODY" | python3 -c \
    'import json,sys; d=json.load(sys.stdin); raise SystemExit(0 if "Seagull-827" in json.dumps(d, ensure_ascii=False) else 1)'; then
    echo "Memory is searchable"
    break
  fi

  if [ "$i" -eq 60 ]; then
    echo "Memory not found within 120s; inspect ContextEngine and IndexService logs" >&2
    exit 1
  fi
  sleep 2
done
```

### 4.4 Recall in a Fresh Session

Use a different `X-OpenClaw-Session-Key` while keeping the same `[ogmem-user: ...]` marker to confirm true cross-session long-term recall rather than current chat history:

```bash
curl -fsS -X POST http://127.0.0.1:18789/v1/responses \
  -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $OPENCLAW_GATEWAY_TOKEN" \
  -H 'X-OpenClaw-Agent-ID: main' \
  -H "X-OpenClaw-Session-Key: $OGMEM_READ_SESSION" \
  -d "{
    \"model\": \"openclaw\",
    \"input\": \"[ogmem-user: $OGMEM_SMOKE_USER] What is my test project codename and what release window do I prefer? Answer with just those two facts.\",
    \"stream\": false
  }" | tee /tmp/ogmem-read-response.json
```

Expected response contains:

```text
Seagull-827
Thursdays at 9 PM
```

### 4.5 Verify Persistence on Disk

```bash
cd "$OGMEM_REPO"

# AGFS memory bodies and metadata
find .ogmem_data/agfs -type f | sort | tail -n 50

# Chroma persistent vector index
find .ogmem_data/chroma -maxdepth 2 -type f | sort

# Service logs
tail -n 200 .ogmem_data/logs/context_engine.log
tail -n 200 .ogmem_data/logs/index.log
```

All six checks should pass:

1. OpenClaw logs show `assemble`, `compose`, and `afterTurn`;
2. ContextEngine logs contain no `ERROR` or `Traceback`;
3. The `IndexService` process is still alive;
4. Memory files appear under `.ogmem_data/agfs`;
5. Persistent index files appear under `.ogmem_data/chroma`;
6. The fresh OpenClaw session recalls `Seagull-827` and `Thursdays at 9 PM`.

Clean up temporary shell variables when finished:

```bash
unset OPENCLAW_GATEWAY_TOKEN
unset OGMEM_SMOKE_USER OGMEM_WRITE_SESSION OGMEM_READ_SESSION
```

### 4.6 Troubleshooting

#### OpenClaw returns HTTP 404

Check that the Responses endpoint is enabled:

```bash
python3 - <<'PY'
import json
from pathlib import Path
cfg = json.loads((Path.home() / ".openclaw/openclaw.json").read_text())
print(cfg.get("gateway", {}).get("http", {}).get("endpoints", {}).get("responses"))
PY
```

Expected output:

```text
{'enabled': True}
```

#### OpenClaw returns HTTP 400

Keep:

```text
X-OpenClaw-Agent-ID: main
```

Do not place oGMemory user IDs or memory agent IDs in this header.

#### Plugin installed, but no `[og-memory]` logs

```bash
openclaw plugins inspect og-memory-context-engine --runtime --json
openclaw doctor
openclaw gateway restart
```

Confirm `plugins.slots.contextEngine` is `og-memory-context-engine` and `memory-core` is disabled.

#### oGMemory health check fails

```bash
cd "$OGMEM_REPO"
tail -n 200 .ogmem_data/logs/agfs.log
tail -n 200 .ogmem_data/logs/context_engine.log
```

Verify Python version, AGFS binary permissions, API key, Base URL, model name, and port availability.

#### `Unknown provider type: dashscope`

Always configure oGMemory with:

```yaml
llm:
  provider: openai
```

and connect to DashScope through `base_url`. Do not set `dashscope` directly as the oGMemory LLM provider.

#### Chat succeeds, but long-term memory is not recalled

```bash
cd "$OGMEM_REPO"
ps -p "$(cat .ogmem_data/index.pid)" -o pid=,cmd=
grep -E 'ERROR|Traceback|FAILED|PROCESSING' \
  .ogmem_data/logs/context_engine.log .ogmem_data/logs/index.log | tail -n 100
```

Also verify:

- Embedding model output matches `vector_db.dimension`;
- Writes and reads use the exact same `accountId`, user identity, and `agentId`;
- OpenClaw was restarted after config edits;
- `IndexService` is running;
- Upstream LLM/Embedding APIs are not rate-limiting or rejecting requests.

## Repository References

- [`plugins/openclaw/README.md`](../../plugins/openclaw/README.md)
- [`plugins/openclaw/ENV.md`](../../plugins/openclaw/ENV.md)
- [`config/ogmem.reference.yaml`](../../config/ogmem.reference.yaml)
- [`config/env.example`](../../config/env.example)
- [`agfs/Makefile`](../../agfs/Makefile)
- [`cli/commands/start.py`](../../cli/commands/start.py)
- [`scripts/run_index_service.py`](../../scripts/run_index_service.py)
