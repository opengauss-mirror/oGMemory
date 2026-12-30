-- ContextEngine SQL Storage Schema
-- Single source of truth — all stores call ensure_schema() in schema.py
-- which executes this file.  Run standalone with: psql -f db_schema.sql
--
-- Every statement is idempotent (IF NOT EXISTS / DO $$ EXCEPTION).
-- NOTE: No explicit BEGIN/COMMIT — the Python caller (ensure_schema)
-- manages the transaction via psycopg2.  If running standalone with
-- psql, autocommit behaviour applies by default.

-- Main node storage (replaces flat files: content.md, .abstract.md, .overview.md, .meta.json)
CREATE TABLE IF NOT EXISTS context_nodes (
    uri          VARCHAR(512) PRIMARY KEY,
    account_id   VARCHAR(128) NOT NULL,
    owner_space  VARCHAR(191) NOT NULL,
    category     VARCHAR(64)  NOT NULL,
    context_type VARCHAR(32)  NOT NULL,
    level        INTEGER      NOT NULL DEFAULT 0,
    status       VARCHAR(16)  NOT NULL DEFAULT 'ACTIVE',
    content      TEXT         NOT NULL DEFAULT '',
    abstract     TEXT         NOT NULL DEFAULT '',
    overview     TEXT         NOT NULL DEFAULT '',
    relations    JSONB        NOT NULL DEFAULT '[]',
    metadata     JSONB        NOT NULL DEFAULT '{}',
    version      INTEGER      NOT NULL DEFAULT 1,
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_cn_account  ON context_nodes (account_id);
CREATE INDEX IF NOT EXISTS idx_cn_owner   ON context_nodes (account_id, owner_space);
CREATE INDEX IF NOT EXISTS idx_cn_category ON context_nodes (account_id, category);
CREATE INDEX IF NOT EXISTS idx_cn_uri_prefix ON context_nodes (uri varchar_pattern_ops);

-- Outbox events (replaces .outbox/*.json files)
CREATE TABLE IF NOT EXISTS outbox_events (
    event_id      VARCHAR(36)  PRIMARY KEY,
    event_type    VARCHAR(32)  NOT NULL,
    uri           VARCHAR(512) NOT NULL,
    account_id    VARCHAR(128) NOT NULL,
    payload       JSONB        NOT NULL DEFAULT '{}',
    status        VARCHAR(16)  NOT NULL DEFAULT 'PENDING',
    retry_count   INTEGER      NOT NULL DEFAULT 0,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    next_retry_at TIMESTAMPTZ,
    worker_id     VARCHAR(64),
    locked_at     TIMESTAMPTZ,
    seq           BIGSERIAL
);

CREATE INDEX IF NOT EXISTS idx_oe_pending ON outbox_events (account_id, status, next_retry_at)
    WHERE status IN ('PENDING', 'PROCESSING');

-- Ad-hoc migration: seq column for pre-existing tables.
-- No-op when CREATE TABLE above already included it.
-- NOTE: cannot use ALTER TABLE ADD BIGSERIAL directly (PG16 rejects it);
-- instead add the column as BIGINT, then bind a dedicated sequence.
DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = 'outbox_events' AND column_name = 'seq'
    ) THEN
        CREATE SEQUENCE IF NOT EXISTS outbox_events_seq_seq;
        ALTER TABLE outbox_events ADD COLUMN seq BIGINT NOT NULL DEFAULT nextval('outbox_events_seq_seq');
        ALTER SEQUENCE outbox_events_seq_seq OWNED BY outbox_events.seq;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_oe_seq ON outbox_events (seq);
CREATE INDEX IF NOT EXISTS idx_oe_uri_unfinished
    ON outbox_events (account_id, uri, seq)
    WHERE status IN ('PENDING', 'PROCESSING');

-- Relation edges (replaces .relations.json per-node files)
CREATE TABLE IF NOT EXISTS relation_edges (
    from_uri      VARCHAR(512) NOT NULL,
    to_uri        VARCHAR(512) NOT NULL,
    relation_type VARCHAR(64)  NOT NULL,
    weight        DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    reason        TEXT         NOT NULL DEFAULT '',
    account_id    VARCHAR(128) NOT NULL,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    PRIMARY KEY (from_uri, to_uri, relation_type)
);

CREATE INDEX IF NOT EXISTS idx_re_from ON relation_edges (from_uri);
CREATE INDEX IF NOT EXISTS idx_re_to   ON relation_edges (to_uri);

-- Keep canonical relation labels consistent with edge_projection_jobs.
-- CREATE TABLE IF NOT EXISTS alone does not widen existing installations.
-- Do not narrow databases that already use a wider or unbounded type.
DO $widen_relation_type$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'relation_edges'
          AND column_name = 'relation_type'
          AND data_type IN ('character varying', 'nvarchar2')
          AND character_maximum_length < 256
    ) THEN
        ALTER TABLE relation_edges ALTER COLUMN relation_type TYPE VARCHAR(256);
    END IF;
END $widen_relation_type$;

-- S8R-03P durable semantic-search projection for accepted relation edges.
-- JSONB keeps the disposable embedding projection backend-portable; canonical
-- relation identity and lifecycle remain owned by relation_edges.
ALTER TABLE relation_edges ADD COLUMN IF NOT EXISTS projection_edge_id VARCHAR(64);
ALTER TABLE relation_edges ADD COLUMN IF NOT EXISTS edge_projection JSONB;
CREATE UNIQUE INDEX IF NOT EXISTS idx_re_projection_edge_id
    ON relation_edges (account_id, projection_edge_id)
    WHERE projection_edge_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS edge_projection_jobs (
    account_id VARCHAR(128) NOT NULL,
    edge_id VARCHAR(64) NOT NULL,
    source_uri VARCHAR(512) NOT NULL,
    target_uri VARCHAR(512) NOT NULL,
    relation_type VARCHAR(256) NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    target_text TEXT NOT NULL DEFAULT '',
    source_revision INTEGER NOT NULL,
    target_revision INTEGER NOT NULL,
    representation_version VARCHAR(64) NOT NULL,
    embedding_profile VARCHAR(128) NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING','PROCESSING','COMPLETE','FAILED')),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    claim_token VARCHAR(64),
    mutation_batch_key BIGINT,
    next_retry_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (account_id, edge_id)
);
CREATE INDEX IF NOT EXISTS idx_edge_projection_jobs_pending
    ON edge_projection_jobs (account_id, status, next_retry_at)
    WHERE status IN ('PENDING','FAILED');
ALTER TABLE edge_projection_jobs ADD COLUMN IF NOT EXISTS claim_token VARCHAR(64);
ALTER TABLE edge_projection_jobs ADD COLUMN IF NOT EXISTS mutation_batch_key BIGINT;
CREATE INDEX IF NOT EXISTS idx_edge_projection_jobs_source
    ON edge_projection_jobs (account_id, source_uri);
CREATE INDEX IF NOT EXISTS idx_edge_projection_jobs_target
    ON edge_projection_jobs (account_id, target_uri);
ALTER TABLE edge_projection_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE edge_projection_jobs FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON edge_projection_jobs;
CREATE POLICY tenant_isolation ON edge_projection_jobs
    USING (account_id = current_setting('app.account_id', true)
        AND (current_setting('app.scope_mode', true) = 'system_worker'
             OR EXISTS (SELECT 1 FROM context_nodes target WHERE target.account_id = edge_projection_jobs.account_id
                        AND target.uri = edge_projection_jobs.target_uri)))
    WITH CHECK (account_id = current_setting('app.account_id', true));

CREATE OR REPLACE FUNCTION ogmem_graph_projection_batch_key()
RETURNS BIGINT AS $$
BEGIN
    RETURN NULLIF(current_setting('app.graph_projection_batch_key'), '')::bigint;
EXCEPTION WHEN undefined_object THEN
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION invalidate_edge_projections_for_node_update()
RETURNS TRIGGER AS $$
DECLARE
    job RECORD;
    caller_scope TEXT := current_setting('app.scope_mode', true);
    refreshed_edges TEXT[] := ARRAY[]::TEXT[];
    active_batch_key BIGINT := ogmem_graph_projection_batch_key();
    wakeup_id TEXT;
    wakeup_ids TEXT[] := ARRAY[]::TEXT[];
BEGIN
    IF (OLD.version, OLD.content, OLD.abstract, OLD.overview)
       IS DISTINCT FROM
       (NEW.version, NEW.content, NEW.abstract, NEW.overview) THEN
        PERFORM set_config('app.scope_mode', 'system_worker', true);
        FOR job IN SELECT * FROM edge_projection_jobs
                    WHERE account_id = NEW.account_id
                      AND (source_uri = NEW.uri OR target_uri = NEW.uri)
                    ORDER BY edge_id FOR UPDATE
        LOOP
            -- Target-based encodings reuse vectors when the source version advances.
            -- A completed projection can follow a source-only revision in place.
            IF job.source_uri = NEW.uri AND job.target_uri <> NEW.uri
               AND job.status = 'COMPLETE' AND job.claim_token IS NULL
               AND job.source_revision = OLD.version
               AND job.representation_version IN (
                   'relation-target-v2', 'relation-target-factorized-full-v1'
               ) THEN
                UPDATE relation_edges
                   SET edge_projection = jsonb_set(
                           edge_projection, '{source_revision}', NEW.version::text::jsonb),
                       updated_at = NOW()
                 WHERE account_id = NEW.account_id AND projection_edge_id = job.edge_id
                   AND from_uri = job.source_uri AND to_uri = job.target_uri
                   AND relation_type = job.relation_type
                   AND edge_projection->>'edge_id' = job.edge_id
                   AND edge_projection->>'representation_version' = job.representation_version
                   AND edge_projection->>'embedding_profile' = job.embedding_profile
                   AND edge_projection->'source_revision' = job.source_revision::text::jsonb
                   AND edge_projection->'target_revision' = job.target_revision::text::jsonb;
                IF FOUND THEN
                    UPDATE edge_projection_jobs
                       SET source_revision = NEW.version, updated_at = NOW()
                     WHERE account_id = NEW.account_id AND edge_id = job.edge_id;
                    refreshed_edges := array_append(refreshed_edges, job.edge_id::text);
                    CONTINUE;
                END IF;
            END IF;
        UPDATE edge_projection_jobs
           SET source_revision = CASE WHEN source_uri = NEW.uri THEN NEW.version ELSE source_revision END,
               target_revision = CASE WHEN target_uri = NEW.uri THEN NEW.version ELSE target_revision END,
               target_text = CASE WHEN target_uri = NEW.uri
                                  THEN concat_ws(E'\n', NEW.abstract, NEW.overview, NEW.content)
                                  ELSE target_text END,
               status = 'PENDING', last_error = NULL,
               mutation_batch_key = active_batch_key,
               next_retry_at = CASE
                   WHEN status = 'PENDING' AND next_retry_at IS NOT NULL THEN next_retry_at
                   WHEN active_batch_key IS NULL THEN NULL
                   ELSE NOW() + INTERVAL '30 seconds'
               END,
               claim_token = NULL,
               updated_at = NOW()
         WHERE account_id = NEW.account_id
           AND edge_id = job.edge_id;
            -- Same transaction as invalidation: restart cannot lose discovery
            -- even after the ordinary node event was acknowledged.
            wakeup_id := md5(NEW.account_id || job.edge_id || clock_timestamp()::text || random()::text);
            INSERT INTO outbox_events
                (event_id,event_type,uri,account_id,payload,status,retry_count)
            VALUES (wakeup_id,
                    'PROJECT_GRAPH',NEW.uri,NEW.account_id,
                    ('{"edge_id":"' || job.edge_id || '"}')::jsonb,'PENDING',0);
            wakeup_ids := array_append(wakeup_ids, wakeup_id);
        END LOOP;
        UPDATE relation_edges
           SET edge_projection = NULL, updated_at = NOW()
         WHERE account_id = NEW.account_id
           AND (from_uri = NEW.uri OR to_uri = NEW.uri)
           AND projection_edge_id IS NOT NULL
           AND NOT (projection_edge_id = ANY(refreshed_edges));
        PERFORM set_config('app.scope_mode', COALESCE(caller_scope, ''), true);
    END IF;
    IF array_length(wakeup_ids, 1) > 0 THEN
        PERFORM set_config('ogmemory.node_write_events',
            '{"uri":' || to_json(NEW.uri)::text || ',"event_ids":' || array_to_json(wakeup_ids)::text || '}', true);
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS trg_invalidate_edge_projections ON context_nodes;
CREATE TRIGGER trg_invalidate_edge_projections
AFTER UPDATE OF version, content, abstract, overview ON context_nodes
FOR EACH ROW EXECUTE PROCEDURE invalidate_edge_projections_for_node_update();

-- Physical deletion must erase copied target text and revoke worker leases in
-- the same transaction. Recreating a URI at version 1 must not revive an old
-- relation/vector. Match the node -> jobs -> relations write lock order.
CREATE OR REPLACE FUNCTION remove_edge_projections_for_node_delete()
RETURNS TRIGGER AS $$
DECLARE
    job RECORD;
    caller_scope TEXT := current_setting('app.scope_mode', true);
BEGIN
    PERFORM set_config('app.scope_mode', 'system_worker', true);
    FOR job IN SELECT edge_id FROM edge_projection_jobs
                WHERE account_id = OLD.account_id
                  AND (source_uri = OLD.uri OR target_uri = OLD.uri)
                ORDER BY edge_id FOR UPDATE
    LOOP
        DELETE FROM edge_projection_jobs
         WHERE account_id = OLD.account_id AND edge_id = job.edge_id;
    END LOOP;
    DELETE FROM relation_edges
     WHERE account_id = OLD.account_id
       AND (from_uri = OLD.uri OR to_uri = OLD.uri);
    PERFORM set_config('app.scope_mode', COALESCE(caller_scope, ''), true);
    RETURN OLD;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS trg_remove_edge_projections ON context_nodes;
CREATE TRIGGER trg_remove_edge_projections
BEFORE DELETE ON context_nodes
FOR EACH ROW EXECUTE PROCEDURE remove_edge_projections_for_node_delete();

-- Session archives
CREATE TABLE IF NOT EXISTS session_archives (
    archive_id    VARCHAR(64)  NOT NULL,
    session_id    VARCHAR(128) NOT NULL,
    account_id    VARCHAR(128) NOT NULL,
    owner_user_id VARCHAR(128) NOT NULL DEFAULT '',
    owner_agent_id VARCHAR(128) NOT NULL DEFAULT '',
    abstract      TEXT         NOT NULL DEFAULT '',
    overview      TEXT         NOT NULL DEFAULT '',
    messages      JSONB        NOT NULL DEFAULT '[]',
    metadata      JSONB        NOT NULL DEFAULT '{}',
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    PRIMARY KEY (account_id, session_id, archive_id)
);

DO $$ BEGIN
    ALTER TABLE session_archives
        ADD COLUMN owner_user_id VARCHAR(128) NOT NULL DEFAULT '';
EXCEPTION WHEN duplicate_column THEN NULL;
END $$;
DO $$ BEGIN
    ALTER TABLE session_archives
        ADD COLUMN owner_agent_id VARCHAR(128) NOT NULL DEFAULT '';
EXCEPTION WHEN duplicate_column THEN NULL;
END $$;

CREATE INDEX IF NOT EXISTS idx_sa_account_session ON session_archives (account_id, session_id);
CREATE INDEX IF NOT EXISTS idx_sa_session         ON session_archives (session_id);

-- Dream recalls (for recall tracking and consolidation)
CREATE TABLE IF NOT EXISTS dream_recalls (
    id          BIGSERIAL    PRIMARY KEY,
    uri         TEXT         NOT NULL,
    account_id  TEXT         NOT NULL,
    owner_space TEXT         NOT NULL,
    query_text  TEXT,
    score       REAL,
    category    TEXT,
    recalled_at TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_dream_recalls_uri    ON dream_recalls (uri, account_id);
CREATE INDEX IF NOT EXISTS idx_dream_recalls_time   ON dream_recalls (recalled_at);

-- ============================================================
-- Row-Level Security: tenant isolation for Agent-facing tables
-- ============================================================
-- Queue claims use the dedicated worker identity and transaction mode.
-- All RLS DDL runs inside the same transaction as CREATE TABLE
-- so psycopg2 cur.execute() in non-autocommit mode works reliably.

-- context_nodes
ALTER TABLE context_nodes ENABLE ROW LEVEL SECURITY;
ALTER TABLE context_nodes FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON context_nodes;
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
               AND table_name = 'context_nodes' AND column_name = 'owner_space'
               AND character_maximum_length < 191) THEN
        ALTER TABLE context_nodes DROP CONSTRAINT IF EXISTS context_nodes_tenant_write_guard;
        ALTER TABLE context_nodes ALTER COLUMN owner_space TYPE VARCHAR(191);
    END IF;
END $$;
CREATE POLICY tenant_isolation ON context_nodes
    USING (account_id = current_setting('app.account_id', true)
        AND (
            current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
            OR (COALESCE(length(owner_space), 0) > 0 AND owner_space = ANY(
                COALESCE(NULLIF(current_setting('app.owner_spaces', true), ''), '{}')::text[]))
        ))
    WITH CHECK (account_id = current_setting('app.account_id', true)
        AND (
            current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
            OR (COALESCE(length(owner_space), 0) > 0 AND owner_space = ANY(
                COALESCE(NULLIF(current_setting('app.owner_spaces', true), ''), '{}')::text[]))
        ));

-- Preserve pre-upgrade extraction states and immutable stage results.
DO $$ DECLARE tenant VARCHAR(128); migrated BOOLEAN := FALSE;
    prev_account TEXT; prev_scope_mode TEXT; prev_owner_spaces TEXT;
BEGIN
    ALTER TABLE context_nodes NO FORCE ROW LEVEL SECURITY;
    FOR tenant IN
        SELECT DISTINCT account_id FROM context_nodes
        WHERE category IN ('state', 'stage_result') AND owner_space LIKE 'session:%'
    LOOP
        IF NOT migrated THEN
            BEGIN prev_account := current_setting('app.account_id', true); EXCEPTION WHEN undefined_object THEN NULL; END;
            BEGIN prev_scope_mode := current_setting('app.scope_mode', true); EXCEPTION WHEN undefined_object THEN NULL; END;
            BEGIN prev_owner_spaces := current_setting('app.owner_spaces', true); EXCEPTION WHEN undefined_object THEN NULL; END;
            migrated := TRUE;
        END IF;
        PERFORM set_config('app.account_id', tenant, true);
        PERFORM set_config('app.scope_mode', 'system_worker', true);
        PERFORM set_config('app.owner_spaces', '{}', true);
        UPDATE context_nodes
        SET owner_space = 'user:' || (metadata->>'owner_user_id')
        WHERE account_id = tenant
          AND category IN ('state', 'stage_result')
          AND owner_space = 'session:' || (metadata->>'session_id')
          AND split_part(uri, '/', 3) = tenant
          AND split_part(uri, '/', 4) = 'sessions'
          AND split_part(uri, '/', 5) = metadata->>'session_id'
          AND length(metadata->>'owner_user_id') BETWEEN 1 AND 128
          AND length(metadata->>'owner_agent_id') > 0;
    END LOOP;
    IF migrated THEN
        PERFORM set_config('app.account_id', COALESCE(prev_account, ''), true);
        PERFORM set_config('app.scope_mode', COALESCE(prev_scope_mode, ''), true);
        PERFORM set_config('app.owner_spaces', COALESCE(prev_owner_spaces, ''), true);
    END IF;
    ALTER TABLE context_nodes FORCE ROW LEVEL SECURITY;
END $$;

-- Content-free recovery directory. The owner backfills existing accounts once;
-- the atomic migration restores tenant enforcement before becoming visible.
DO $$ BEGIN
    CREATE TABLE extraction_work_accounts (account_id VARCHAR(128) PRIMARY KEY);
    ALTER TABLE context_nodes NO FORCE ROW LEVEL SECURITY;
    INSERT INTO extraction_work_accounts (account_id)
        SELECT DISTINCT account_id FROM context_nodes WHERE category = 'state' AND status = 'ACTIVE';
    ALTER TABLE context_nodes FORCE ROW LEVEL SECURITY;
EXCEPTION WHEN duplicate_table THEN NULL;
END $$;

-- relation_edges
ALTER TABLE relation_edges ENABLE ROW LEVEL SECURITY;
ALTER TABLE relation_edges FORCE ROW LEVEL SECURITY;
DO $$ BEGIN
    CREATE POLICY tenant_isolation ON relation_edges
        USING (account_id = current_setting('app.account_id', true))
        WITH CHECK (account_id = current_setting('app.account_id', true));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- session_archives
ALTER TABLE session_archives ENABLE ROW LEVEL SECURITY;
ALTER TABLE session_archives FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON session_archives;
CREATE POLICY tenant_isolation ON session_archives
    USING (account_id = current_setting('app.account_id', true)
        AND (current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
            OR (coalesce(length(owner_user_id), 0) > 0 AND owner_user_id = current_setting('app.user_id', true)
                AND (coalesce(owner_agent_id = current_setting('app.agent_id', true), false) OR (
                    coalesce(length(owner_agent_id), 0) = 0
                    AND coalesce(length(current_setting('app.agent_id', true)), 0) = 0)))))
    WITH CHECK (account_id = current_setting('app.account_id', true)
        AND (current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
            OR (coalesce(length(owner_user_id), 0) > 0 AND owner_user_id = current_setting('app.user_id', true)
                AND (coalesce(owner_agent_id = current_setting('app.agent_id', true), false) OR (
                    coalesce(length(owner_agent_id), 0) = 0
                    AND coalesce(length(current_setting('app.agent_id', true)), 0) = 0)))));

DROP POLICY IF EXISTS archive_evidence ON session_archives;
CREATE POLICY archive_evidence ON session_archives FOR SELECT
    USING (account_id = current_setting('app.account_id', true)
        AND coalesce(length(owner_user_id), 0) > 0 AND owner_user_id = current_setting('app.user_id', true)
        AND current_setting('app.worker_mode', true) = 'archive_evidence');

-- Use a nonempty key in databases that treat empty text as NULL.
-- "/" cannot be an Agent ID because identities are URI path segments.
CREATE OR REPLACE FUNCTION ogmemory_tool_result_agent_key(text) RETURNS text AS $$
    SELECT CASE WHEN $1 = '/' THEN NULL::text
                WHEN length($1) > 0 THEN $1
                ELSE COALESCE(''::text, '/'::text) END
$$ LANGUAGE sql IMMUTABLE;

-- Complete logical tool outputs externalized from ordinary memory messages.
CREATE TABLE IF NOT EXISTS tool_result_artifacts (
    account_id       VARCHAR(128) NOT NULL,
    session_id       VARCHAR(128) NOT NULL,
    owner_user_id    VARCHAR(128) NOT NULL,
    owner_agent_id   VARCHAR(128) NOT NULL,
    artifact_id      VARCHAR(96)  NOT NULL,
    output_text      TEXT         NOT NULL,
    metadata         JSONB        NOT NULL,
    content_sha256   VARCHAR(64)  NOT NULL,
    created_at       TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    PRIMARY KEY (account_id, session_id, owner_user_id, owner_agent_id, artifact_id)
);
CREATE INDEX IF NOT EXISTS idx_tool_result_artifacts_list
    ON tool_result_artifacts
       (account_id, session_id, owner_user_id, owner_agent_id, artifact_id DESC);
ALTER TABLE tool_result_artifacts ENABLE ROW LEVEL SECURITY;
ALTER TABLE tool_result_artifacts FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON tool_result_artifacts;
    CREATE POLICY tenant_isolation ON tool_result_artifacts
        USING (account_id = current_setting('app.account_id', true)
            AND (
                current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
                OR (coalesce(length(owner_user_id), 0) > 0
                    AND COALESCE(owner_agent_id = ogmemory_tool_result_agent_key(current_setting('app.agent_id', true)), false)
                    AND ('user:' || owner_user_id) = ANY(
                    COALESCE(NULLIF(current_setting('app.owner_spaces', true), ''), '{}')::text[]))
            ))
        WITH CHECK (account_id = current_setting('app.account_id', true)
            AND (
                current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
                OR (coalesce(length(owner_user_id), 0) > 0
                    AND COALESCE(owner_agent_id = ogmemory_tool_result_agent_key(current_setting('app.agent_id', true)), false)
                    AND ('user:' || owner_user_id) = ANY(
                    COALESCE(NULLIF(current_setting('app.owner_spaces', true), ''), '{}')::text[]))
            ));

-- dream_recalls
ALTER TABLE dream_recalls ENABLE ROW LEVEL SECURITY;
ALTER TABLE dream_recalls FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS dream_recalls_tenant ON dream_recalls;
CREATE POLICY dream_recalls_tenant ON dream_recalls
    USING (account_id = current_setting('app.account_id', true)
        AND (
            current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
            OR (COALESCE(length(owner_space), 0) > 0 AND owner_space = ANY(
                COALESCE(NULLIF(current_setting('app.owner_spaces', true), ''), '{}')::text[]))
        ))
    WITH CHECK (account_id = current_setting('app.account_id', true)
        AND (
            current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
            OR (COALESCE(length(owner_space), 0) > 0 AND owner_space = ANY(
                COALESCE(NULLIF(current_setting('app.owner_spaces', true), ''), '{}')::text[]))
        ));

-- ============================================================
-- Control-plane tables (auth, API keys, roles, audit logs)
-- ============================================================
-- No RLS — control-plane ops run server-side with full authority.
-- Tenant isolation is enforced by application layer.

-- BEGIN CONTROL PLANE
CREATE TABLE IF NOT EXISTS cp_accounts (
    account_id   VARCHAR(128) PRIMARY KEY,
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    status       VARCHAR(16)  NOT NULL DEFAULT 'active',
    authz_rev    BIGINT       NOT NULL DEFAULT 1
);
ALTER TABLE cp_accounts ADD COLUMN IF NOT EXISTS registry_rev BIGINT NOT NULL DEFAULT 0;
ALTER TABLE cp_accounts ADD COLUMN IF NOT EXISTS authz_rev BIGINT NOT NULL DEFAULT 1;

CREATE TABLE IF NOT EXISTS cp_users (
    account_id   VARCHAR(128) NOT NULL,
    user_id      VARCHAR(128) NOT NULL,
    role         VARCHAR(16)  NOT NULL DEFAULT 'user',
    key          VARCHAR(64)  NOT NULL,
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    status       VARCHAR(16)  NOT NULL DEFAULT 'active',
    identity_gen VARCHAR(36) NOT NULL DEFAULT '',
    PRIMARY KEY (account_id, user_id)
);
ALTER TABLE cp_users ADD COLUMN IF NOT EXISTS identity_gen VARCHAR(36) NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_cp_users_key ON cp_users (key) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS cp_agents (
    account_id     VARCHAR(128) NOT NULL,
    agent_id       VARCHAR(128) NOT NULL,
    owner_user_id  VARCHAR(128) NOT NULL,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    status         VARCHAR(16)  NOT NULL DEFAULT 'active',
    identity_gen VARCHAR(36) NOT NULL DEFAULT '',
    PRIMARY KEY (account_id, agent_id)
);
ALTER TABLE cp_agents ADD COLUMN IF NOT EXISTS identity_gen VARCHAR(36) NOT NULL DEFAULT '';
ALTER TABLE cp_agents ADD COLUMN IF NOT EXISTS status VARCHAR(16) NOT NULL DEFAULT 'active';
ALTER TABLE cp_agents ADD COLUMN IF NOT EXISTS purpose VARCHAR(32) NOT NULL DEFAULT '';
ALTER TABLE cp_agents ADD COLUMN IF NOT EXISTS provisioning_operation_id VARCHAR(64) NOT NULL DEFAULT '';
ALTER TABLE cp_agents ADD COLUMN IF NOT EXISTS display_name VARCHAR(64) NOT NULL DEFAULT '';
ALTER TABLE cp_agents ADD COLUMN IF NOT EXISTS description VARCHAR(240) NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_cp_agents_owner_active
    ON cp_agents (account_id, owner_user_id, agent_id) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS cp_audit_logs (
    log_id      VARCHAR(36)  PRIMARY KEY,
    account_id  VARCHAR(128) NOT NULL,
    actor       VARCHAR(128) NOT NULL DEFAULT '',
    target      VARCHAR(256) NOT NULL DEFAULT '',
    action      VARCHAR(64)  NOT NULL DEFAULT '',
    timestamp   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    result      VARCHAR(32)  NOT NULL DEFAULT '',
    trace_id    VARCHAR(36)  NOT NULL DEFAULT '',
    details     JSONB        NOT NULL DEFAULT '{}'
);
ALTER TABLE cp_audit_logs ADD COLUMN IF NOT EXISTS lifecycle_rev BIGINT NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS idx_cp_audit_account_lifecycle_rev ON cp_audit_logs (account_id, lifecycle_rev);
CREATE INDEX IF NOT EXISTS idx_cp_audit_account ON cp_audit_logs (account_id);
CREATE INDEX IF NOT EXISTS idx_cp_audit_account_action_result_ts ON cp_audit_logs (account_id, action, result, timestamp);
-- END CONTROL PLANE

-- Protected workspace-sync registry. Canonical local paths stay in the JSON
-- state owned by the server control plane and never enter ContextFS/index
-- metadata. SQL row locks make lease and dirty-state transitions atomic across
-- application workers.
CREATE TABLE IF NOT EXISTS code_workspace_sync_roots (
    account_id       VARCHAR(128) NOT NULL,
    root_id          VARCHAR(128) NOT NULL,
    state            JSONB        NOT NULL DEFAULT '{}',
    lease_owner      VARCHAR(128),
    lease_expires_at TIMESTAMPTZ,
    created_at       TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    PRIMARY KEY (account_id, root_id)
);
CREATE INDEX IF NOT EXISTS idx_workspace_sync_due
    ON code_workspace_sync_roots (account_id, lease_expires_at, updated_at);

-- ============================================================
-- Agent lifecycle traces
-- ============================================================
-- Hook events are stored independently from context_nodes so trace capture
-- never enters the retrieval, extraction, chunking, or vector-index paths.

CREATE SEQUENCE IF NOT EXISTS trace_event_index_seq;

CREATE TABLE IF NOT EXISTS trace_events (
    event_id       VARCHAR(64)  NOT NULL,
    uri            VARCHAR(512) PRIMARY KEY,
    account_id     VARCHAR(128) NOT NULL,
    owner_space    VARCHAR(128) NOT NULL,
    agent_id       VARCHAR(128) NOT NULL,
    session_id     VARCHAR(128) NOT NULL,
    hook_type      VARCHAR(64)  NOT NULL,
    event_index    BIGINT       NOT NULL DEFAULT nextval('trace_event_index_seq'),
    event_time     TIMESTAMPTZ  NOT NULL,
    content        JSONB        NOT NULL DEFAULT '{}',
    abstract       TEXT         NOT NULL DEFAULT '',
    overview       TEXT         NOT NULL DEFAULT '',
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    UNIQUE (account_id, event_id)
);
CREATE INDEX IF NOT EXISTS idx_trace_events_session
    ON trace_events (account_id, owner_space, agent_id, session_id, event_index);
CREATE INDEX IF NOT EXISTS idx_trace_events_batch
    ON trace_events (account_id, owner_space, agent_id, session_id,
                     (COALESCE(content->>'write_batch_id', '')), event_index);
CREATE INDEX IF NOT EXISTS idx_trace_events_hook_time
    ON trace_events (account_id, hook_type, event_time DESC);
CREATE INDEX IF NOT EXISTS idx_trace_events_agent_time
    ON trace_events (account_id, agent_id, event_time DESC);

ALTER TABLE trace_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE trace_events FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON trace_events;
CREATE POLICY tenant_isolation ON trace_events
    USING (account_id = current_setting('app.account_id', true)
        AND (
            current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
            OR (COALESCE(length(owner_space), 0) > 0 AND owner_space = ANY(
                COALESCE(NULLIF(current_setting('app.owner_spaces', true), ''), '{}')::text[]))
        ))
    WITH CHECK (account_id = current_setting('app.account_id', true)
        AND (
            current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
            OR (COALESCE(length(owner_space), 0) > 0 AND owner_space = ANY(
                COALESCE(NULLIF(current_setting('app.owner_spaces', true), ''), '{}')::text[]))
        ));

CREATE TABLE IF NOT EXISTS trace_sessions (
    turn_id                VARCHAR(64)  NOT NULL,
    uri                    VARCHAR(512) PRIMARY KEY,
    account_id             VARCHAR(128) NOT NULL,
    owner_space            VARCHAR(128) NOT NULL,
    agent_id               VARCHAR(128) NOT NULL,
    session_id             VARCHAR(128) NOT NULL,
    started_at             TIMESTAMPTZ  NOT NULL,
    ended_at               TIMESTAMPTZ  NOT NULL,
    event_count            INTEGER      NOT NULL DEFAULT 0,
    abstract               TEXT         NOT NULL DEFAULT '',
    overview               TEXT         NOT NULL DEFAULT '',
    content                JSONB        NOT NULL DEFAULT '[]',
    metadata               JSONB        NOT NULL DEFAULT '{}',
    status                 VARCHAR(16)  NOT NULL DEFAULT 'finalized',
    stop_event_index       BIGINT       NOT NULL,
    prev_stop_event_index  BIGINT,
    created_at             TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at             TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    UNIQUE (account_id, turn_id)
);

CREATE INDEX IF NOT EXISTS idx_trace_sessions_session
    ON trace_sessions (account_id, session_id, stop_event_index);
CREATE INDEX IF NOT EXISTS idx_trace_sessions_time
    ON trace_sessions (account_id, ended_at DESC);

CREATE TABLE IF NOT EXISTS trace_session_events (
    account_id    VARCHAR(128) NOT NULL,
    evidence_uri  VARCHAR(512) NOT NULL,
    ordinal       BIGINT       NOT NULL,
    event         JSONB        NOT NULL DEFAULT '{}',
    PRIMARY KEY (account_id, evidence_uri, ordinal),
    FOREIGN KEY (evidence_uri) REFERENCES trace_sessions(uri) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS skill_candidates (
    candidate_id           VARCHAR(512) PRIMARY KEY,
    account_id             VARCHAR(128) NOT NULL,
    agent_id               VARCHAR(128) NOT NULL,
    capability_key         VARCHAR(128),
    state                  VARCHAR(16)  NOT NULL DEFAULT 'pending'
                           CHECK (state IN ('pending', 'processing', 'assessed', 'consumed', 'skipped', 'held')),
    assessment             JSONB        NOT NULL DEFAULT '{}',
    attempts               INTEGER      NOT NULL DEFAULT 0,
    compile_attempts       INTEGER      NOT NULL DEFAULT 0,
    next_attempt_at        TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    lease_owner            VARCHAR(128),
    lease_until            TIMESTAMPTZ,
    skill_uri              VARCHAR(512),
    consumed_at            TIMESTAMPTZ,
    error                  TEXT,
    created_at             TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at             TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    UNIQUE (account_id, candidate_id)
);

CREATE TABLE IF NOT EXISTS skill_candidate_evidence (
    account_id             VARCHAR(128) NOT NULL,
    candidate_id           VARCHAR(512) NOT NULL,
    evidence_uri           VARCHAR(512) NOT NULL,
    evidence_type          VARCHAR(32)  NOT NULL DEFAULT 'trace',
    session_id             VARCHAR(128) NOT NULL,
    created_at             TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    PRIMARY KEY (account_id, candidate_id, evidence_uri),
    FOREIGN KEY (account_id, candidate_id)
        REFERENCES skill_candidates(account_id, candidate_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_skill_candidates_pending
    ON skill_candidates (account_id, next_attempt_at, created_at)
    WHERE state IN ('pending', 'processing');
CREATE INDEX IF NOT EXISTS idx_skill_candidates_capability
    ON skill_candidates (
        account_id, agent_id, capability_key,
        next_attempt_at, created_at
    )
    WHERE state IN ('assessed', 'processing');
CREATE INDEX IF NOT EXISTS idx_skill_candidate_evidence_uri
    ON skill_candidate_evidence (account_id, evidence_uri);
CREATE INDEX IF NOT EXISTS idx_skill_candidate_evidence_session
    ON skill_candidate_evidence (account_id, session_id);

-- Durable support ledger for exact worked-example session accounting. Example
-- hashes prevent revised content from inheriting support from an older example
-- that used the same positional identifier.
CREATE TABLE IF NOT EXISTS skill_example_evidence (
    account_id             VARCHAR(128) NOT NULL,
    skill_uri              VARCHAR(512) NOT NULL,
    example_id             VARCHAR(64)  NOT NULL,
    example_hash           CHAR(64)     NOT NULL,
    evidence_uri           VARCHAR(512) NOT NULL,
    session_id             VARCHAR(128) NOT NULL,
    created_at             TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    PRIMARY KEY (
        account_id, skill_uri, example_id, example_hash, evidence_uri
    )
);

CREATE INDEX IF NOT EXISTS idx_skill_example_evidence_sessions
    ON skill_example_evidence (
        account_id, skill_uri, example_id, example_hash, session_id
    );

-- Durable scheduler queue. It contains tenant identifiers only; workers bind
-- tenant RLS before reading trace content. This is not a skill registry.
CREATE TABLE IF NOT EXISTS skill_work_accounts (
    account_id  VARCHAR(128) PRIMARY KEY,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );

-- Trace length is no longer an eligibility signal. Requeue only candidates
-- rejected by the retired total-character guard; all other terminal decisions
-- remain untouched. Existing installations already FORCE RLS on this table,
-- so the table owner must temporarily regain its migration-only bypass. The
-- DO statement is atomic: an error restores the original FORCE setting.
DO $$ BEGIN
    ALTER TABLE skill_candidates NO FORCE ROW LEVEL SECURITY;
    ALTER TABLE skill_candidates DROP CONSTRAINT IF EXISTS skill_candidates_tenant_write_guard;
    UPDATE skill_candidates
    SET state = 'pending', error = NULL, next_attempt_at = NOW(), updated_at = NOW()
    WHERE state = 'skipped'
      AND error = 'trace exceeds configured assessment character budget';
    ALTER TABLE skill_candidates FORCE ROW LEVEL SECURITY;
END $$;

ALTER TABLE trace_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE trace_sessions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON trace_sessions;
CREATE POLICY tenant_isolation ON trace_sessions
    USING (account_id = current_setting('app.account_id', true)
        AND (
            current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
            OR (COALESCE(length(owner_space), 0) > 0 AND owner_space = ANY(
                COALESCE(NULLIF(current_setting('app.owner_spaces', true), ''), '{}')::text[]))
        ))
    WITH CHECK (account_id = current_setting('app.account_id', true)
        AND (
            current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
            OR (COALESCE(length(owner_space), 0) > 0 AND owner_space = ANY(
                COALESCE(NULLIF(current_setting('app.owner_spaces', true), ''), '{}')::text[]))
        ));

ALTER TABLE trace_session_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE trace_session_events FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON trace_session_events;
CREATE POLICY tenant_isolation ON trace_session_events
    USING (account_id = current_setting('app.account_id', true)
        AND EXISTS (SELECT 1 FROM trace_sessions parent
                    WHERE parent.account_id = trace_session_events.account_id
                      AND parent.uri = trace_session_events.evidence_uri));

CREATE OR REPLACE FUNCTION require_visible_trace_parent() RETURNS trigger AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM trace_sessions parent
                   WHERE parent.account_id = NEW.account_id AND parent.uri = NEW.evidence_uri) THEN
        RAISE EXCEPTION 'Trace event requires a visible parent trace' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS require_visible_trace_parent ON trace_session_events;
CREATE TRIGGER require_visible_trace_parent BEFORE INSERT OR UPDATE ON trace_session_events
    FOR EACH ROW EXECUTE PROCEDURE require_visible_trace_parent();

ALTER TABLE skill_candidates ENABLE ROW LEVEL SECURITY;
ALTER TABLE skill_candidates FORCE ROW LEVEL SECURITY;
DO $$ BEGIN
    CREATE POLICY tenant_isolation ON skill_candidates
        USING (account_id = current_setting('app.account_id', true))
        WITH CHECK (account_id = current_setting('app.account_id', true));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

ALTER TABLE skill_candidate_evidence ENABLE ROW LEVEL SECURITY;
ALTER TABLE skill_candidate_evidence FORCE ROW LEVEL SECURITY;
DO $$ BEGIN
    CREATE POLICY tenant_isolation ON skill_candidate_evidence
        USING (account_id = current_setting('app.account_id', true))
        WITH CHECK (account_id = current_setting('app.account_id', true));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

ALTER TABLE skill_example_evidence ENABLE ROW LEVEL SECURITY;
ALTER TABLE skill_example_evidence FORCE ROW LEVEL SECURITY;
DO $$ BEGIN
    CREATE POLICY tenant_isolation ON skill_example_evidence
        USING (account_id = current_setting('app.account_id', true))
        WITH CHECK (account_id = current_setting('app.account_id', true));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- ============================================================
-- Memory Credits Billing & Dual-Ledger Metering
-- ============================================================
-- Customer-facing credit tables use tenant RLS (app.account_id).
-- Platform-internal model cost dark-ledger (billing_internal_cost_events),
-- global rate cards / plans, and account subscription states
-- (billing_account_subscriptions) are ROOT-managed without tenant RLS.

-- 1. Versioned rate cards (customer credit rules + internal provider cost rates)
CREATE TABLE IF NOT EXISTS billing_rate_cards (
    rate_card_id         VARCHAR(64)  NOT NULL,
    version              INTEGER      NOT NULL,
    card_kind            VARCHAR(16)  NOT NULL CHECK (card_kind IN ('credit_rule', 'internal_cost')),
    meter_key            VARCHAR(64)  NOT NULL,
    match_provider       VARCHAR(64)  NOT NULL DEFAULT '*',
    match_model          VARCHAR(128) NOT NULL DEFAULT '*',
    base_milli_credits   BIGINT       NOT NULL DEFAULT 0 CHECK (base_milli_credits >= 0),
    unit_step            BIGINT       NOT NULL DEFAULT 1 CHECK (unit_step >= 1),
    step_milli_credits   BIGINT       NOT NULL DEFAULT 0 CHECK (step_milli_credits >= 0),
    internal_cost_micros BIGINT       NOT NULL DEFAULT 0 CHECK (internal_cost_micros >= 0),
    currency             VARCHAR(8)   NOT NULL DEFAULT 'USD',
    effective_from       TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    effective_to         TIMESTAMPTZ,
    PRIMARY KEY (rate_card_id, version, card_kind, meter_key, match_provider, match_model)
);

ALTER TABLE billing_rate_cards ADD COLUMN IF NOT EXISTS metric VARCHAR(16)
    CHECK (metric IN ('calls', 'chars', 'duration_ms', 'events'));
ALTER TABLE billing_rate_cards ADD COLUMN IF NOT EXISTS label VARCHAR(128);
ALTER TABLE billing_rate_cards ADD COLUMN IF NOT EXISTS quota_exempt BOOLEAN;
ALTER TABLE billing_rate_cards ADD COLUMN IF NOT EXISTS pricing_version INTEGER;

CREATE TABLE IF NOT EXISTS billing_rate_catalog (
    catalog_id SMALLINT PRIMARY KEY CHECK (catalog_id = 1),
    revision BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS billing_pending_rate_cards (
    batch_id BIGSERIAL,
    preserve_version BOOLEAN NOT NULL,
    LIKE billing_rate_cards INCLUDING CONSTRAINTS,
    PRIMARY KEY (batch_id, rate_card_id, version, card_kind, meter_key, match_provider, match_model)
);

ALTER TABLE billing_pending_rate_cards ADD COLUMN IF NOT EXISTS metric VARCHAR(16)
    CHECK (metric IN ('calls', 'chars', 'duration_ms', 'events'));
ALTER TABLE billing_pending_rate_cards ADD COLUMN IF NOT EXISTS label VARCHAR(128);
ALTER TABLE billing_pending_rate_cards ADD COLUMN IF NOT EXISTS quota_exempt BOOLEAN;
ALTER TABLE billing_pending_rate_cards ADD COLUMN IF NOT EXISTS pricing_version INTEGER;
ALTER TABLE billing_pending_rate_cards ADD COLUMN IF NOT EXISTS audit_log_id VARCHAR(36) REFERENCES cp_audit_logs(log_id);

CREATE TABLE IF NOT EXISTS billing_expired_rate_card_batches (
    batch_id BIGINT PRIMARY KEY,
    version INTEGER NOT NULL,
    expired_rule_count INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS billing_rate_card_versions (
    rate_card_id VARCHAR(64) NOT NULL,
    card_kind VARCHAR(16) NOT NULL,
    version INTEGER NOT NULL,
    PRIMARY KEY (rate_card_id, card_kind)
);

-- 2. Customer credit usage events (public ledger — zero model/token/cost leakage)
CREATE TABLE IF NOT EXISTS billing_credit_events (
    event_id          VARCHAR(36)  PRIMARY KEY,
    idempotency_key   VARCHAR(256) NOT NULL,
    occurred_at       TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    account_id        VARCHAR(128) NOT NULL,
    user_id           VARCHAR(128) NOT NULL DEFAULT '',
    agent_id          VARCHAR(128) NOT NULL DEFAULT '',
    session_id        VARCHAR(128) NOT NULL DEFAULT '',
    trace_id          VARCHAR(64)  NOT NULL DEFAULT '',
    transport         VARCHAR(24)  NOT NULL DEFAULT 'http',
    stage             VARCHAR(48)  NOT NULL,
    meter_key         VARCHAR(64)  NOT NULL,
    billing_mode      VARCHAR(24)  NOT NULL DEFAULT 'managed',
    input_units       BIGINT       NOT NULL DEFAULT 0 CHECK (input_units >= 0),
    unit_name         VARCHAR(24)  NOT NULL DEFAULT 'call',
    milli_credits     BIGINT       NOT NULL DEFAULT 0 CHECK (milli_credits >= 0),
    rate_card_version INTEGER      NOT NULL DEFAULT 1,
    metadata          JSONB        NOT NULL DEFAULT '{}',
    UNIQUE (account_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_bce_acct_time ON billing_credit_events (account_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_bce_acct_user ON billing_credit_events (account_id, user_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_bce_trace     ON billing_credit_events (account_id, trace_id);
CREATE INDEX IF NOT EXISTS idx_bce_acct_meter_event ON billing_credit_events (account_id, meter_key, event_id);

CREATE TABLE IF NOT EXISTS billing_trace_ids (
    account_id VARCHAR(128) NOT NULL,
    trace_hash VARCHAR(32) NOT NULL,
    PRIMARY KEY (account_id, trace_hash)
);

CREATE TABLE IF NOT EXISTS billing_trace_totals (
    account_id VARCHAR(128) NOT NULL,
    scope_key VARCHAR(64) NOT NULL,
    rate_card_version INTEGER NOT NULL,
    input_units BIGINT NOT NULL,
    milli_credits BIGINT NOT NULL,
    PRIMARY KEY (account_id, scope_key, rate_card_version)
);

-- 3. Platform internal provider cost dark-ledger (ROOT-only, never exposed to ADMIN/MEMBER)
CREATE TABLE IF NOT EXISTS billing_internal_cost_events (
    event_id             VARCHAR(36)  PRIMARY KEY,
    idempotency_key      VARCHAR(256) NOT NULL,
    occurred_at          TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    account_id           VARCHAR(128) NOT NULL,
    user_id              VARCHAR(128) NOT NULL DEFAULT '',
    agent_id             VARCHAR(128) NOT NULL DEFAULT '',
    session_id           VARCHAR(128) NOT NULL DEFAULT '',
    trace_id             VARCHAR(64)  NOT NULL DEFAULT '',
    stage                VARCHAR(48)  NOT NULL,
    provider             VARCHAR(64)  NOT NULL DEFAULT '',
    model                VARCHAR(128) NOT NULL DEFAULT '',
    token_kind           VARCHAR(32)  NOT NULL,
    tokens               BIGINT       NOT NULL DEFAULT 0 CHECK (tokens >= 0),
    local_cache_hit      BOOLEAN      NOT NULL DEFAULT FALSE,
    estimated            BOOLEAN      NOT NULL DEFAULT FALSE,
    internal_cost_micros BIGINT       NOT NULL DEFAULT 0 CHECK (internal_cost_micros >= 0),
    currency             VARCHAR(8)   NOT NULL DEFAULT 'USD',
    rate_card_version    INTEGER      NOT NULL DEFAULT 1,
    metadata             JSONB        NOT NULL DEFAULT '{}',
    UNIQUE (account_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_bice_acct_time  ON billing_internal_cost_events (account_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_bice_model_time ON billing_internal_cost_events (model, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_bice_trace      ON billing_internal_cost_events (account_id, trace_id);

-- 4. Hourly & daily pre-aggregated usage rollups
CREATE TABLE IF NOT EXISTS billing_usage_rollups (
    bucket_start         TIMESTAMPTZ  NOT NULL,
    granularity          VARCHAR(8)   NOT NULL,
    account_id           VARCHAR(128) NOT NULL,
    user_id              VARCHAR(128) NOT NULL DEFAULT '',
    agent_id             VARCHAR(128) NOT NULL DEFAULT '',
    stage                VARCHAR(48)  NOT NULL,
    meter_key            VARCHAR(64)  NOT NULL,
    event_count          BIGINT       NOT NULL DEFAULT 0,
    total_input_units    BIGINT       NOT NULL DEFAULT 0,
    total_milli_credits  BIGINT       NOT NULL DEFAULT 0,
    internal_cost_micros BIGINT       NOT NULL DEFAULT 0,
    updated_at           TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    PRIMARY KEY (bucket_start, granularity, account_id, user_id, agent_id, stage, meter_key)
);
CREATE INDEX IF NOT EXISTS idx_bur_acct_gran_bucket
    ON billing_usage_rollups (account_id, granularity, bucket_start DESC);

-- 5. Hourly storage metering snapshots
CREATE TABLE IF NOT EXISTS billing_storage_snapshots (
    snapshot_hour         TIMESTAMPTZ  NOT NULL,
    account_id            VARCHAR(128) NOT NULL,
    owner_space           VARCHAR(128) NOT NULL DEFAULT '*',
    resource_type         VARCHAR(32)  NOT NULL,
    object_count          BIGINT       NOT NULL DEFAULT 0,
    logical_bytes         BIGINT       NOT NULL DEFAULT 0,
    estimated_index_bytes BIGINT       NOT NULL DEFAULT 0,
    milli_credits         BIGINT       NOT NULL DEFAULT 0,
    created_at            TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    PRIMARY KEY (snapshot_hour, account_id, owner_space, resource_type)
);
CREATE INDEX IF NOT EXISTS idx_bss_acct_hour
    ON billing_storage_snapshots (account_id, snapshot_hour DESC);

-- 6. Subscription plans and progressive quota policies (Phase 2 ready)
CREATE TABLE IF NOT EXISTS billing_plans (
    plan_id               VARCHAR(64)  PRIMARY KEY,
    name                  VARCHAR(128) NOT NULL,
    billing_mode          VARCHAR(24)  NOT NULL DEFAULT 'managed',
    monthly_milli_credits BIGINT       NOT NULL DEFAULT 0,
    rate_card_id          VARCHAR(64)  NOT NULL DEFAULT 'default',
    quota_policy          JSONB        NOT NULL DEFAULT '{}',
    is_active             BOOLEAN      NOT NULL DEFAULT TRUE,
    created_at            TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- 7. Per-tenant subscription and credit wallet state (Phase 2 ready)
CREATE TABLE IF NOT EXISTS billing_account_subscriptions (
    account_id            VARCHAR(128) PRIMARY KEY,
    plan_id               VARCHAR(64)  NOT NULL REFERENCES billing_plans(plan_id),
    billing_mode          VARCHAR(24)  NOT NULL DEFAULT 'managed',
    status                VARCHAR(24)  NOT NULL DEFAULT 'active',
    milli_credit_balance  BIGINT       NOT NULL DEFAULT 0,
    alert_threshold_pct   INTEGER      NOT NULL DEFAULT 80,
    quota_overrides       JSONB        NOT NULL DEFAULT '{}',
    webhook_url           VARCHAR(512) NOT NULL DEFAULT '',
    updated_at            TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS billing_plan_pricing_history (
    plan_id        VARCHAR(64) NOT NULL,
    effective_from TIMESTAMPTZ,
    revision_id    BIGSERIAL PRIMARY KEY,
    rate_card_id   VARCHAR(64) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bpph_plan_time
    ON billing_plan_pricing_history (plan_id, effective_from, revision_id);
CREATE INDEX IF NOT EXISTS idx_bpph_pending
    ON billing_plan_pricing_history (revision_id) WHERE effective_from IS NULL;
CREATE TABLE IF NOT EXISTS billing_subscription_pricing_history (
    account_id     VARCHAR(128) NOT NULL,
    effective_from TIMESTAMPTZ,
    revision_id    BIGSERIAL PRIMARY KEY,
    plan_id        VARCHAR(64) NOT NULL,
    billing_mode   VARCHAR(24) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bsph_account_time
    ON billing_subscription_pricing_history (account_id, effective_from, revision_id);
CREATE INDEX IF NOT EXISTS idx_bsph_pending
    ON billing_subscription_pricing_history (revision_id) WHERE effective_from IS NULL;

CREATE OR REPLACE FUNCTION ogmem_record_plan_pricing()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF OLD.rate_card_id = NEW.rate_card_id THEN
            RETURN NEW;
        END IF;
        INSERT INTO billing_plan_pricing_history (plan_id, effective_from, rate_card_id)
        SELECT OLD.plan_id, '-infinity'::timestamptz, OLD.rate_card_id
        WHERE NOT EXISTS (SELECT 1 FROM billing_plan_pricing_history WHERE plan_id = OLD.plan_id);
    END IF;
    INSERT INTO billing_plan_pricing_history (plan_id, rate_card_id)
    VALUES (NEW.plan_id, NEW.rate_card_id);
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS trg_record_plan_pricing ON billing_plans;
CREATE TRIGGER trg_record_plan_pricing AFTER INSERT OR UPDATE OF rate_card_id ON billing_plans
    FOR EACH ROW EXECUTE PROCEDURE ogmem_record_plan_pricing();

CREATE OR REPLACE FUNCTION ogmem_record_subscription_pricing()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF OLD.plan_id = NEW.plan_id AND OLD.billing_mode = NEW.billing_mode THEN
            RETURN NEW;
        END IF;
        INSERT INTO billing_subscription_pricing_history (account_id, effective_from, plan_id, billing_mode)
        SELECT OLD.account_id, '-infinity'::timestamptz, OLD.plan_id, OLD.billing_mode
        WHERE NOT EXISTS (SELECT 1 FROM billing_subscription_pricing_history WHERE account_id = OLD.account_id);
    END IF;
    INSERT INTO billing_subscription_pricing_history (account_id, plan_id, billing_mode)
    VALUES (NEW.account_id, NEW.plan_id, NEW.billing_mode);
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS trg_record_subscription_pricing ON billing_account_subscriptions;
CREATE TRIGGER trg_record_subscription_pricing AFTER INSERT OR UPDATE OF plan_id, billing_mode
    ON billing_account_subscriptions FOR EACH ROW EXECUTE PROCEDURE ogmem_record_subscription_pricing();

-- 8. Immutable append-only credit balance ledger (Phase 2 ready)
CREATE TABLE IF NOT EXISTS billing_credit_ledger (
    ledger_id           VARCHAR(36)  PRIMARY KEY,
    account_id          VARCHAR(128) NOT NULL,
    idempotency_key     VARCHAR(256) NOT NULL,
    entry_type          VARCHAR(24)  NOT NULL,
    delta_milli_credits BIGINT       NOT NULL,
    balance_after       BIGINT       NOT NULL,
    ref_type            VARCHAR(32)  NOT NULL DEFAULT '',
    ref_id              VARCHAR(128) NOT NULL DEFAULT '',
    note                TEXT         NOT NULL DEFAULT '',
    created_at          TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    UNIQUE (account_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_bcl_acct_time ON billing_credit_ledger (account_id, created_at DESC);

-- 9. Non-RLS billing account directory (tenant identifiers only; populated on billing writes)
CREATE TABLE IF NOT EXISTS billing_known_accounts (
    account_id VARCHAR(128) PRIMARY KEY,
    updated_at TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE OR REPLACE FUNCTION ogmem_register_billing_storage_account()
RETURNS TRIGGER LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    IF NEW.account_id IS NOT NULL AND length(NEW.account_id) > 0 THEN
        EXECUTE format(
            'INSERT INTO %I.billing_storage_accounts (account_id) SELECT $1 '
            'WHERE NOT EXISTS (SELECT 1 FROM %I.billing_storage_accounts WHERE account_id = $1)',
            TG_TABLE_SCHEMA, TG_TABLE_SCHEMA
        ) USING NEW.account_id;
    END IF;
    RETURN NEW;
EXCEPTION WHEN unique_violation THEN
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION ogmem_register_billing_storage_account() FROM PUBLIC;

DROP TRIGGER IF EXISTS trg_billing_storage_account ON context_nodes;
CREATE TRIGGER trg_billing_storage_account AFTER INSERT OR UPDATE OF account_id ON context_nodes
    FOR EACH ROW EXECUTE PROCEDURE ogmem_register_billing_storage_account();
DROP TRIGGER IF EXISTS trg_billing_storage_account ON relation_edges;
CREATE TRIGGER trg_billing_storage_account AFTER INSERT OR UPDATE OF account_id ON relation_edges
    FOR EACH ROW EXECUTE PROCEDURE ogmem_register_billing_storage_account();
DROP TRIGGER IF EXISTS trg_billing_storage_account ON session_archives;
CREATE TRIGGER trg_billing_storage_account AFTER INSERT OR UPDATE OF account_id ON session_archives
    FOR EACH ROW EXECUTE PROCEDURE ogmem_register_billing_storage_account();
DROP TRIGGER IF EXISTS trg_billing_storage_account ON trace_events;
CREATE TRIGGER trg_billing_storage_account AFTER INSERT OR UPDATE OF account_id ON trace_events
    FOR EACH ROW EXECUTE PROCEDURE ogmem_register_billing_storage_account();
DROP TRIGGER IF EXISTS trg_billing_storage_account ON trace_sessions;
CREATE TRIGGER trg_billing_storage_account AFTER INSERT OR UPDATE OF account_id ON trace_sessions
    FOR EACH ROW EXECUTE PROCEDURE ogmem_register_billing_storage_account();
DROP TRIGGER IF EXISTS trg_billing_storage_account ON trace_session_events;
CREATE TRIGGER trg_billing_storage_account AFTER INSERT OR UPDATE OF account_id ON trace_session_events
    FOR EACH ROW EXECUTE PROCEDURE ogmem_register_billing_storage_account();

-- Backfill only on first installation, using the same tables as the triggers.
DO $$
DECLARE
    source_table text;
BEGIN
    CREATE TABLE billing_storage_accounts (account_id VARCHAR(128) PRIMARY KEY);
    FOR source_table IN
        SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=current_schema() AND NOT t.tgisinternal
          AND t.tgfoid='ogmem_register_billing_storage_account()'::regprocedure
    LOOP
        EXECUTE format('ALTER TABLE %I NO FORCE ROW LEVEL SECURITY', source_table);
        EXECUTE format(
            'INSERT INTO billing_storage_accounts (account_id) '
            'SELECT DISTINCT src.account_id FROM %I src WHERE length(src.account_id) > 0 '
            'AND NOT EXISTS (SELECT 1 FROM billing_storage_accounts known WHERE known.account_id = src.account_id)',
            source_table
        );
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', source_table);
    END LOOP;
EXCEPTION WHEN duplicate_table THEN NULL;
END $$;

-- Tenant RLS isolation on customer-facing billing tables
ALTER TABLE billing_credit_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE billing_credit_events FORCE ROW LEVEL SECURITY;
DO $$ BEGIN
    CREATE POLICY tenant_isolation ON billing_credit_events
        USING (account_id = current_setting('app.account_id', true))
        WITH CHECK (account_id = current_setting('app.account_id', true));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

ALTER TABLE billing_trace_ids ENABLE ROW LEVEL SECURITY;
ALTER TABLE billing_trace_ids FORCE ROW LEVEL SECURITY;
DO $$ BEGIN
    CREATE POLICY tenant_isolation ON billing_trace_ids
        USING (account_id = current_setting('app.account_id', true))
        WITH CHECK (account_id = current_setting('app.account_id', true));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

ALTER TABLE billing_trace_totals ENABLE ROW LEVEL SECURITY;
ALTER TABLE billing_trace_totals FORCE ROW LEVEL SECURITY;
DO $$ BEGIN
    CREATE POLICY tenant_isolation ON billing_trace_totals
        USING (account_id = current_setting('app.account_id', true))
        WITH CHECK (account_id = current_setting('app.account_id', true));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

ALTER TABLE billing_usage_rollups ENABLE ROW LEVEL SECURITY;
ALTER TABLE billing_usage_rollups FORCE ROW LEVEL SECURITY;
DO $$ BEGIN
    CREATE POLICY tenant_isolation ON billing_usage_rollups
        USING (account_id = current_setting('app.account_id', true))
        WITH CHECK (account_id = current_setting('app.account_id', true));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

ALTER TABLE billing_storage_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE billing_storage_snapshots FORCE ROW LEVEL SECURITY;
DO $$ BEGIN
    CREATE POLICY tenant_isolation ON billing_storage_snapshots
        USING (account_id = current_setting('app.account_id', true))
        WITH CHECK (account_id = current_setting('app.account_id', true));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

ALTER TABLE billing_credit_ledger ENABLE ROW LEVEL SECURITY;
ALTER TABLE billing_credit_ledger FORCE ROW LEVEL SECURITY;
DO $$ BEGIN
    CREATE POLICY tenant_isolation ON billing_credit_ledger
        USING (account_id = current_setting('app.account_id', true))
        WITH CHECK (account_id = current_setting('app.account_id', true));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TABLE code_workspace_sync_accounts (account_id VARCHAR(128) PRIMARY KEY);
    ALTER TABLE code_workspace_sync_roots NO FORCE ROW LEVEL SECURITY;
    INSERT INTO code_workspace_sync_accounts SELECT DISTINCT account_id FROM code_workspace_sync_roots;
    ALTER TABLE code_workspace_sync_roots FORCE ROW LEVEL SECURITY;
EXCEPTION WHEN duplicate_table THEN NULL;
END $$;

CREATE OR REPLACE FUNCTION remember_workspace_sync_account() RETURNS trigger AS $$
BEGIN
    INSERT INTO code_workspace_sync_accounts VALUES (NEW.account_id);
    RETURN NEW;
EXCEPTION WHEN unique_violation THEN RETURN NEW;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS remember_workspace_sync_account ON code_workspace_sync_roots;
CREATE TRIGGER remember_workspace_sync_account AFTER INSERT ON code_workspace_sync_roots
    FOR EACH ROW EXECUTE PROCEDURE remember_workspace_sync_account();

ALTER TABLE outbox_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE outbox_events FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON outbox_events;
CREATE POLICY tenant_isolation ON outbox_events
    USING (account_id = current_setting('app.account_id', true)
        OR (current_user = 'ogmem_worker' AND current_setting('app.worker_mode', true) = 'outbox_claim'))
    WITH CHECK (account_id = current_setting('app.account_id', true)
        OR (current_user = 'ogmem_worker' AND current_setting('app.worker_mode', true) = 'outbox_claim'));

DO $$ BEGIN
    CREATE TABLE outbox_known_accounts (account_id VARCHAR(128) PRIMARY KEY);
    ALTER TABLE outbox_events NO FORCE ROW LEVEL SECURITY;
    INSERT INTO outbox_known_accounts SELECT DISTINCT account_id FROM outbox_events;
    ALTER TABLE outbox_events FORCE ROW LEVEL SECURITY;
EXCEPTION WHEN duplicate_table THEN NULL;
END $$;

CREATE OR REPLACE FUNCTION remember_outbox_account() RETURNS trigger AS $$
BEGIN
    INSERT INTO outbox_known_accounts SELECT NEW.account_id
    WHERE NOT EXISTS (SELECT 1 FROM outbox_known_accounts WHERE account_id = NEW.account_id);
    RETURN NEW;
EXCEPTION WHEN unique_violation THEN RETURN NEW;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS remember_outbox_account ON outbox_events;
CREATE TRIGGER remember_outbox_account AFTER INSERT ON outbox_events
    FOR EACH ROW EXECUTE PROCEDURE remember_outbox_account();

ALTER TABLE code_workspace_sync_roots ENABLE ROW LEVEL SECURITY;
ALTER TABLE code_workspace_sync_roots FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON code_workspace_sync_roots;
CREATE POLICY tenant_isolation ON code_workspace_sync_roots
    USING (account_id = current_setting('app.account_id', true))
    WITH CHECK (account_id = current_setting('app.account_id', true));

-- Feedback journal and point-in-time, de-identified per-run projection inputs.
CREATE TABLE IF NOT EXISTS feedback_clock (
    account_id VARCHAR(128) NOT NULL,
    watermark BIGINT NOT NULL,
    PRIMARY KEY (account_id)
);
ALTER TABLE feedback_clock ENABLE ROW LEVEL SECURITY;
ALTER TABLE feedback_clock FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON feedback_clock;
CREATE POLICY tenant_isolation ON feedback_clock
    USING (account_id = current_setting('app.account_id', true))
    WITH CHECK (account_id = current_setting('app.account_id', true));

-- Removing the active generation invalidates in-flight observations, including on session ID reuse.
CREATE TABLE IF NOT EXISTS feedback_sessions (
    account_id VARCHAR(128) NOT NULL,
    owner_space VARCHAR(191) NOT NULL,
    session_id VARCHAR(128) NOT NULL,
    generation VARCHAR(32) NOT NULL,
    PRIMARY KEY (account_id, owner_space, session_id)
);
ALTER TABLE feedback_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE feedback_sessions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON feedback_sessions;
CREATE POLICY tenant_isolation ON feedback_sessions
    USING (account_id = current_setting('app.account_id', true) AND (
        current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
        OR owner_space = 'user:' || current_setting('app.user_id', true)))
    WITH CHECK (account_id = current_setting('app.account_id', true) AND (
        current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
        OR owner_space = 'user:' || current_setting('app.user_id', true)));

CREATE TABLE IF NOT EXISTS feedback_log (
    account_id VARCHAR(128) NOT NULL,
    owner_space VARCHAR(191) NOT NULL,
    agent_id VARCHAR(128) NOT NULL,
    scope_id VARCHAR(64) NOT NULL,
    session_id VARCHAR(128),
    run_id VARCHAR(191),
    kind VARCHAR(16) NOT NULL,
    entry_key VARCHAR(64) NOT NULL,
    event_key VARCHAR(64) NOT NULL,
    seq BIGINT NOT NULL,
    payload JSONB NOT NULL,
    UNIQUE (account_id, scope_id, entry_key),
    UNIQUE (account_id, scope_id, event_key),
    PRIMARY KEY (account_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_feedback_log ON feedback_log (account_id, scope_id, run_id, seq);
CREATE INDEX IF NOT EXISTS idx_feedback_session ON feedback_log (account_id, owner_space, session_id, scope_id);
DO $feedback_upgrade$
DECLARE
    col RECORD;
BEGIN
    FOR col IN
        SELECT c.relname, a.attname
          FROM pg_catalog.pg_attribute a
          JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
          JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = current_schema() AND c.relkind = 'r'
           AND a.attnotnull AND NOT a.attisdropped
           AND (c.relname, a.attname) IN (
               ('feedback_log', 'run_id'),
               ('feedback_log', 'session_id'),
               ('feedback_revocations', 'session_id')
           )
    LOOP
        EXECUTE 'ALTER TABLE ' || quote_ident(current_schema()) || '.' || quote_ident(col.relname)
             || ' ALTER COLUMN ' || quote_ident(col.attname) || ' DROP NOT NULL';
    END LOOP;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_index i
          JOIN pg_catalog.pg_class idx ON idx.oid = i.indexrelid
          JOIN pg_catalog.pg_namespace n ON n.oid = idx.relnamespace
         WHERE n.nspname = current_schema() AND idx.relname = 'idx_feedback_retrieval'
           AND i.indpred IS NOT NULL
           AND pg_catalog.pg_get_expr(i.indpred, i.indrelid) LIKE '%run_id%'
    ) THEN
        EXECUTE 'DROP INDEX ' || quote_ident(current_schema()) || '.idx_feedback_retrieval';
    END IF;
END $feedback_upgrade$;
CREATE INDEX IF NOT EXISTS idx_feedback_retrieval ON feedback_log (account_id, scope_id, (payload->>'retrieval_id'))
    WHERE kind='assessment';
ALTER TABLE feedback_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE feedback_log FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON feedback_log;
CREATE POLICY tenant_isolation ON feedback_log
    USING (account_id = current_setting('app.account_id', true) AND (
        current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
        OR owner_space = 'user:' || current_setting('app.user_id', true)))
    WITH CHECK (account_id = current_setting('app.account_id', true) AND (
        current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
        OR owner_space = 'user:' || current_setting('app.user_id', true)));

CREATE TABLE IF NOT EXISTS feedback_utility_history (
    account_id VARCHAR(128) NOT NULL,
    agent_id VARCHAR(128) NOT NULL,
    access_id VARCHAR(64) NOT NULL,
    scope_id VARCHAR(64) NOT NULL,
    run_key VARCHAR(64) NOT NULL,
    seq BIGINT NOT NULL,
    payload JSONB,
    PRIMARY KEY (account_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_feedback_utility_history ON feedback_utility_history (account_id, access_id, run_key, seq);
ALTER TABLE feedback_utility_history ENABLE ROW LEVEL SECURITY;
ALTER TABLE feedback_utility_history FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON feedback_utility_history;
CREATE POLICY tenant_isolation ON feedback_utility_history
    USING (account_id = current_setting('app.account_id', true))
    WITH CHECK (account_id = current_setting('app.account_id', true));

CREATE TABLE IF NOT EXISTS feedback_dependencies (
    account_id VARCHAR(128) NOT NULL,
    owner_space VARCHAR(191) NOT NULL,
    agent_id VARCHAR(128) NOT NULL,
    scope_id VARCHAR(64) NOT NULL,
    ref_key VARCHAR(64) NOT NULL,
    seq BIGINT NOT NULL,
    PRIMARY KEY (account_id, ref_key, seq)
);
CREATE INDEX IF NOT EXISTS idx_feedback_dependencies ON feedback_dependencies (account_id, scope_id, seq);
ALTER TABLE feedback_dependencies ENABLE ROW LEVEL SECURITY;
ALTER TABLE feedback_dependencies FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON feedback_dependencies;
CREATE POLICY tenant_isolation ON feedback_dependencies
    USING (account_id = current_setting('app.account_id', true) AND (
        current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
        OR owner_space = 'user:' || current_setting('app.user_id', true)))
    WITH CHECK (account_id = current_setting('app.account_id', true) AND (
        current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
        OR owner_space = 'user:' || current_setting('app.user_id', true)));

CREATE TABLE IF NOT EXISTS feedback_revocations (
    account_id VARCHAR(128) NOT NULL,
    owner_space VARCHAR(191) NOT NULL,
    agent_id VARCHAR(128) NOT NULL,
    scope_id VARCHAR(64) NOT NULL,
    session_id VARCHAR(128),
    source_hash VARCHAR(64) NOT NULL,
    PRIMARY KEY (account_id, scope_id, source_hash)
);
CREATE INDEX IF NOT EXISTS idx_feedback_revocations_owner
    ON feedback_revocations (account_id, owner_space, agent_id, source_hash);
ALTER TABLE feedback_revocations ENABLE ROW LEVEL SECURITY;
ALTER TABLE feedback_revocations FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON feedback_revocations;
CREATE POLICY tenant_isolation ON feedback_revocations
    USING (account_id = current_setting('app.account_id', true) AND (
        current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
        OR owner_space = 'user:' || current_setting('app.user_id', true)))
    WITH CHECK (account_id = current_setting('app.account_id', true) AND (
        current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
        OR owner_space = 'user:' || current_setting('app.user_id', true)));
