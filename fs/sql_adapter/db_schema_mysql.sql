-- ContextEngine MySQL 8.0.17+ Canonical SQL Storage Schema
-- Single source of truth for MySQL DB-First deployments.
-- Minimum supported server version: MySQL 8.0.17 (requires expression defaults
-- from 8.0.13, enforced CHECK constraints from 8.0.16, and NO PAD binary
-- collation utf8mb4_0900_bin from 8.0.17).
-- Every statement is idempotent (CREATE TABLE IF NOT EXISTS; triggers use
-- CREATE TRIGGER without DROP so re-initialization never opens an unguarded
-- write window — errno 1359 ER_TRG_ALREADY_EXISTS is handled only for
-- CREATE TRIGGER statements) and executed statement-by-statement by
-- apply_mysql_schema() in fs/sql_adapter/schema.py.
--
-- Notes:
--   * All tables use InnoDB + utf8mb4_0900_bin (NO PAD binary collation) for
--     case-sensitive and trailing-space-sensitive URI/ID semantics matching
--     PostgreSQL/openGauss key ordering and uniqueness.
--   * All timestamps use DATETIME(6) stored in UTC (connection sets time_zone='+00:00').
--   * Wide composite uniqueness keys use an AUTO_INCREMENT PRIMARY KEY paired
--     with a 64-byte ASCII SHA-256 generated UNIQUE KEY to stay well within
--     InnoDB's 3072-byte max key length limit.

-- BEGIN TRANSACTION LOCKS
-- Transaction-scoped advisory lock coordination table (released automatically on COMMIT/ROLLBACK)
CREATE TABLE IF NOT EXISTS ogmem_xact_locks (
    lock_key BIGINT NOT NULL PRIMARY KEY
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
-- END TRANSACTION LOCKS

-- Main node storage
CREATE TABLE IF NOT EXISTS context_nodes (
    uri          VARCHAR(512) NOT NULL PRIMARY KEY,
    account_id   VARCHAR(128) NOT NULL,
    owner_space  VARCHAR(191) NOT NULL,
    category     VARCHAR(64)  NOT NULL,
    context_type VARCHAR(32)  NOT NULL,
    level        INT          NOT NULL DEFAULT 0,
    status       VARCHAR(16)  NOT NULL DEFAULT 'ACTIVE',
    content      LONGTEXT     NOT NULL DEFAULT (''),
    abstract     LONGTEXT     NOT NULL DEFAULT (''),
    overview     LONGTEXT     NOT NULL DEFAULT (''),
    relations    JSON         NOT NULL DEFAULT (JSON_ARRAY()),
    metadata     JSON         NOT NULL DEFAULT (JSON_OBJECT()),
    version      INT          NOT NULL DEFAULT 1,
    created_at   DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at   DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    INDEX idx_cn_account (account_id),
    INDEX idx_cn_owner (account_id, owner_space),
    INDEX idx_cn_category (account_id, category)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

-- Content-free recovery directory
CREATE TABLE IF NOT EXISTS extraction_work_accounts (
    account_id VARCHAR(128) NOT NULL PRIMARY KEY
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

-- Outbox events
CREATE TABLE IF NOT EXISTS outbox_events (
    event_id      VARCHAR(36)  NOT NULL PRIMARY KEY,
    event_type    VARCHAR(32)  NOT NULL,
    uri           VARCHAR(512) NOT NULL,
    account_id    VARCHAR(128) NOT NULL,
    payload       JSON         NOT NULL DEFAULT (JSON_OBJECT()),
    status        VARCHAR(16)  NOT NULL DEFAULT 'PENDING',
    retry_count   INT          NOT NULL DEFAULT 0,
    created_at    DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    next_retry_at DATETIME(6)  NULL,
    worker_id     VARCHAR(64)  NULL,
    locked_at     DATETIME(6)  NULL,
    seq           BIGINT       NOT NULL AUTO_INCREMENT,
    UNIQUE KEY idx_oe_seq (seq),
    INDEX idx_oe_pending (account_id, status, next_retry_at),
    INDEX idx_oe_uri_unfinished (account_id, uri, seq)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

-- Relation edges (AUTO_INCREMENT PK + SHA-256 generated UNIQUE KEY avoids InnoDB 3072-byte cap)
CREATE TABLE IF NOT EXISTS relation_edges (
    id                 BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,
    from_uri           VARCHAR(512) NOT NULL,
    to_uri             VARCHAR(512) NOT NULL,
    relation_type      VARCHAR(256) NOT NULL,
    weight             DOUBLE       NOT NULL DEFAULT 0.0,
    reason             LONGTEXT     NOT NULL DEFAULT (''),
    account_id         VARCHAR(128) NOT NULL,
    created_at         DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at         DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    projection_edge_id VARCHAR(64)  NULL,
    edge_projection    JSON         NULL,
    edge_pk            CHAR(64) CHARACTER SET ascii COLLATE ascii_bin
        GENERATED ALWAYS AS (
            SHA2(
                CONCAT(
                    OCTET_LENGTH(from_uri), ':', from_uri, '|',
                    OCTET_LENGTH(to_uri), ':', to_uri, '|',
                    OCTET_LENGTH(relation_type), ':', relation_type
                ),
                256
            )
        ) STORED,
    UNIQUE KEY uq_relation_edges_pk (edge_pk),
    INDEX idx_re_from (from_uri),
    INDEX idx_re_to (to_uri),
    INDEX idx_re_account (account_id),
    UNIQUE KEY idx_re_projection_edge_id (account_id, projection_edge_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

-- Durable semantic-search projection jobs for accepted relation edges
CREATE TABLE IF NOT EXISTS edge_projection_jobs (
    account_id             VARCHAR(128) NOT NULL,
    edge_id                VARCHAR(64)  NOT NULL,
    source_uri             VARCHAR(512) NOT NULL,
    target_uri             VARCHAR(512) NOT NULL,
    relation_type          VARCHAR(256) NOT NULL,
    reason                 LONGTEXT     NOT NULL DEFAULT (''),
    target_text            LONGTEXT     NOT NULL DEFAULT (''),
    source_revision        INT          NOT NULL,
    target_revision        INT          NOT NULL,
    representation_version VARCHAR(64)  NOT NULL,
    embedding_profile      VARCHAR(128) NOT NULL,
    status                 VARCHAR(16)  NOT NULL DEFAULT 'PENDING',
    attempt_count          INT          NOT NULL DEFAULT 0,
    last_error             LONGTEXT     NULL,
    claim_token            VARCHAR(64)  NULL,
    mutation_batch_key     BIGINT       NULL,
    next_retry_at          DATETIME(6)  NULL,
    created_at             DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at             DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (account_id, edge_id),
    CHECK (status IN ('PENDING', 'PROCESSING', 'COMPLETE', 'FAILED')),
    INDEX idx_edge_projection_jobs_pending (account_id, status, next_retry_at),
    INDEX idx_edge_projection_jobs_source (account_id, source_uri),
    INDEX idx_edge_projection_jobs_target (account_id, target_uri)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

-- Keep relation_edges and edge_projection_jobs consistent in the same transaction
-- as context_nodes updates/deletes (equivalent to PostgreSQL triggers in db_schema.sql).
-- Never DROP existing triggers during routine init (avoids an unguarded DDL window);
-- existing triggers raise ER_TRG_ALREADY_EXISTS (1359) which apply_mysql_schema() ignores
-- exclusively on CREATE TRIGGER statements.
CREATE TRIGGER trg_invalidate_edge_projections
AFTER UPDATE ON context_nodes
FOR EACH ROW
BEGIN
    DECLARE v_done INT DEFAULT 0;
    DECLARE v_edge_id VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;
    DECLARE v_source_uri VARCHAR(512) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;
    DECLARE v_target_uri VARCHAR(512) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;
    DECLARE v_relation_type VARCHAR(256) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;
    DECLARE v_status VARCHAR(16) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;
    DECLARE v_claim_token VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;
    DECLARE v_source_rev INT;
    DECLARE v_target_rev INT;
    DECLARE v_rep_ver VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;
    DECLARE v_emb_prof VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;
    DECLARE v_active_batch_key BIGINT DEFAULT NULL;
    DECLARE v_wakeup_id VARCHAR(36) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;
    DECLARE v_refreshed_edges JSON;
    DECLARE v_wakeup_ids JSON;
    DECLARE v_cur CURSOR FOR
        SELECT edge_id, source_uri, target_uri, relation_type, status, claim_token,
               source_revision, target_revision, representation_version, embedding_profile
          FROM edge_projection_jobs
         WHERE account_id = NEW.account_id
           AND (source_uri = NEW.uri OR target_uri = NEW.uri)
         ORDER BY edge_id
         FOR UPDATE;
    DECLARE CONTINUE HANDLER FOR NOT FOUND SET v_done = 1;

    IF NOT (
        OLD.version <=> NEW.version
        AND OLD.content <=> NEW.content
        AND OLD.abstract <=> NEW.abstract
        AND OLD.overview <=> NEW.overview
    ) THEN
        SET v_refreshed_edges = JSON_ARRAY();
        SET v_wakeup_ids = JSON_ARRAY();
        IF @ogmem_graph_projection_batch_key IS NOT NULL
           AND CAST(@ogmem_graph_projection_batch_key AS CHAR) <> '' THEN
            SET v_active_batch_key = CAST(@ogmem_graph_projection_batch_key AS SIGNED);
        END IF;

        OPEN v_cur;
        job_loop: LOOP
            FETCH v_cur INTO v_edge_id, v_source_uri, v_target_uri, v_relation_type,
                             v_status, v_claim_token, v_source_rev, v_target_rev,
                             v_rep_ver, v_emb_prof;
            IF v_done = 1 THEN
                LEAVE job_loop;
            END IF;

            IF v_source_uri = NEW.uri AND v_target_uri <> NEW.uri
               AND v_status = 'COMPLETE' AND v_claim_token IS NULL
               AND v_source_rev = OLD.version AND NEW.version <> OLD.version
               AND v_rep_ver IN ('relation-target-v2', 'relation-target-factorized-full-v1') THEN
                UPDATE relation_edges
                   SET edge_projection = JSON_SET(edge_projection, '$.source_revision', NEW.version),
                       updated_at = CURRENT_TIMESTAMP(6)
                 WHERE account_id = NEW.account_id
                   AND projection_edge_id = v_edge_id
                   AND from_uri = v_source_uri
                   AND to_uri = v_target_uri
                   AND relation_type = v_relation_type
                   AND JSON_UNQUOTE(JSON_EXTRACT(edge_projection, '$.edge_id')) COLLATE utf8mb4_0900_bin = v_edge_id
                   AND JSON_UNQUOTE(JSON_EXTRACT(edge_projection, '$.representation_version')) COLLATE utf8mb4_0900_bin = v_rep_ver
                   AND JSON_UNQUOTE(JSON_EXTRACT(edge_projection, '$.embedding_profile')) COLLATE utf8mb4_0900_bin = v_emb_prof
                   AND CAST(JSON_EXTRACT(edge_projection, '$.source_revision') AS SIGNED) = v_source_rev
                   AND CAST(JSON_EXTRACT(edge_projection, '$.target_revision') AS SIGNED) = v_target_rev;
                IF ROW_COUNT() > 0 THEN
                    UPDATE edge_projection_jobs
                       SET source_revision = NEW.version,
                           updated_at = CURRENT_TIMESTAMP(6)
                     WHERE account_id = NEW.account_id AND edge_id = v_edge_id;
                    SET v_refreshed_edges = JSON_ARRAY_APPEND(v_refreshed_edges, '$', v_edge_id);
                    ITERATE job_loop;
                END IF;
            END IF;

            -- Evaluate next_retry_at BEFORE mutating status (MySQL SET is left-to-right).
            UPDATE edge_projection_jobs
               SET source_revision = IF(source_uri = NEW.uri, NEW.version, source_revision),
                   target_revision = IF(target_uri = NEW.uri, NEW.version, target_revision),
                   target_text = IF(
                       target_uri = NEW.uri,
                       CONCAT_WS(CHAR(10 USING utf8mb4), NEW.abstract, NEW.overview, NEW.content),
                       target_text
                   ),
                   next_retry_at = CASE
                       WHEN status = 'PENDING' AND next_retry_at IS NOT NULL THEN next_retry_at
                       WHEN v_active_batch_key IS NULL THEN NULL
                       ELSE DATE_ADD(CURRENT_TIMESTAMP(6), INTERVAL 30 SECOND)
                   END,
                   status = 'PENDING',
                   last_error = NULL,
                   mutation_batch_key = v_active_batch_key,
                   claim_token = NULL,
                   updated_at = CURRENT_TIMESTAMP(6)
             WHERE account_id = NEW.account_id AND edge_id = v_edge_id;

            SET v_wakeup_id = UUID();
            INSERT INTO outbox_events
                (event_id, event_type, uri, account_id, payload, status, retry_count)
            VALUES (
                v_wakeup_id, 'PROJECT_GRAPH', NEW.uri, NEW.account_id,
                JSON_OBJECT('edge_id', v_edge_id), 'PENDING', 0
            );
            SET v_wakeup_ids = JSON_ARRAY_APPEND(v_wakeup_ids, '$', v_wakeup_id);
        END LOOP;
        CLOSE v_cur;

        UPDATE relation_edges
           SET edge_projection = NULL,
               updated_at = CURRENT_TIMESTAMP(6)
         WHERE account_id = NEW.account_id
           AND (from_uri = NEW.uri OR to_uri = NEW.uri)
           AND projection_edge_id IS NOT NULL
           AND NOT JSON_CONTAINS(v_refreshed_edges, JSON_QUOTE(projection_edge_id));

        IF JSON_LENGTH(v_wakeup_ids) > 0 THEN
            SET @ogmemory_node_write_events = CAST(
                JSON_OBJECT('uri', NEW.uri, 'event_ids', v_wakeup_ids) AS CHAR
            );
        END IF;
    END IF;
END;

CREATE TRIGGER trg_remove_edge_projections
BEFORE DELETE ON context_nodes
FOR EACH ROW
BEGIN
    DELETE FROM edge_projection_jobs
     WHERE account_id = OLD.account_id
       AND (source_uri = OLD.uri OR target_uri = OLD.uri)
     ORDER BY edge_id;
    DELETE FROM relation_edges
     WHERE account_id = OLD.account_id
       AND (from_uri = OLD.uri OR to_uri = OLD.uri);
END;

-- Session archives
CREATE TABLE IF NOT EXISTS session_archives (
    archive_id     VARCHAR(64)  NOT NULL,
    session_id     VARCHAR(128) NOT NULL,
    account_id     VARCHAR(128) NOT NULL,
    owner_user_id  VARCHAR(128) NOT NULL DEFAULT '',
    owner_agent_id VARCHAR(128) NOT NULL DEFAULT '',
    abstract       LONGTEXT     NOT NULL DEFAULT (''),
    overview       LONGTEXT     NOT NULL DEFAULT (''),
    messages       JSON         NOT NULL DEFAULT (JSON_ARRAY()),
    metadata       JSON         NOT NULL DEFAULT (JSON_OBJECT()),
    created_at     DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (account_id, session_id, archive_id),
    INDEX idx_sa_account_session (account_id, session_id),
    INDEX idx_sa_session (session_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

-- Dream recalls
CREATE TABLE IF NOT EXISTS dream_recalls (
    id          BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,
    uri         VARCHAR(512) NOT NULL,
    account_id  VARCHAR(128) NOT NULL,
    owner_space VARCHAR(128) NOT NULL,
    query_text  LONGTEXT     NULL,
    score       FLOAT        NULL,
    category    VARCHAR(64)  NULL,
    recalled_at DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    INDEX idx_dream_recalls_uri (uri, account_id),
    INDEX idx_dream_recalls_time (recalled_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

-- Externalized large tool outputs
CREATE TABLE IF NOT EXISTS tool_result_artifacts (
    account_id     VARCHAR(128) NOT NULL,
    session_id     VARCHAR(128) NOT NULL,
    owner_user_id  VARCHAR(128) NOT NULL,
    owner_agent_id VARCHAR(128) NOT NULL,
    artifact_id    VARCHAR(96)  NOT NULL,
    output_text    LONGTEXT     NOT NULL,
    metadata       JSON         NOT NULL,
    content_sha256 VARCHAR(64)  NOT NULL,
    created_at     DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (account_id, session_id, owner_user_id, owner_agent_id, artifact_id),
    INDEX idx_tool_result_artifacts_list (account_id, session_id, owner_user_id, owner_agent_id, artifact_id DESC)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

-- BEGIN CONTROL PLANE
CREATE TABLE IF NOT EXISTS cp_accounts (
    account_id VARCHAR(128) NOT NULL PRIMARY KEY,
    created_at DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    status     VARCHAR(16)  NOT NULL DEFAULT 'active',
    authz_rev  BIGINT       NOT NULL DEFAULT 1
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
ALTER TABLE cp_accounts ADD COLUMN registry_rev BIGINT NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS cp_users (
    account_id VARCHAR(128) NOT NULL,
    user_id    VARCHAR(128) NOT NULL,
    role       VARCHAR(16)  NOT NULL DEFAULT 'user',
    `key`      VARCHAR(64)  NOT NULL,
    created_at DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    status     VARCHAR(16)  NOT NULL DEFAULT 'active',
    identity_gen VARCHAR(36) NOT NULL DEFAULT '',
    PRIMARY KEY (account_id, user_id),
    INDEX idx_cp_users_key (`key`, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
ALTER TABLE cp_users ADD COLUMN identity_gen VARCHAR(36) NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS cp_agents (
    account_id                VARCHAR(128) NOT NULL,
    agent_id                  VARCHAR(128) NOT NULL,
    owner_user_id             VARCHAR(128) NOT NULL,
    created_at                DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    status                    VARCHAR(16)  NOT NULL DEFAULT 'active',
    purpose                   VARCHAR(32)  NOT NULL DEFAULT '',
    provisioning_operation_id VARCHAR(64)  NOT NULL DEFAULT '',
    display_name              VARCHAR(64)  NOT NULL DEFAULT '',
    description               VARCHAR(240) NOT NULL DEFAULT '',
    identity_gen VARCHAR(36) NOT NULL DEFAULT '',
    PRIMARY KEY (account_id, agent_id),
    INDEX idx_cp_agents_owner_active (account_id, owner_user_id, agent_id, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
ALTER TABLE cp_agents ADD COLUMN identity_gen VARCHAR(36) NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS cp_audit_logs (
    log_id     VARCHAR(36)  NOT NULL PRIMARY KEY,
    account_id VARCHAR(128) NOT NULL,
    actor      VARCHAR(128) NOT NULL DEFAULT '',
    target     VARCHAR(256) NOT NULL DEFAULT '',
    action     VARCHAR(64)  NOT NULL DEFAULT '',
    timestamp  DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    result     VARCHAR(32)  NOT NULL DEFAULT '',
    trace_id   VARCHAR(36)  NOT NULL DEFAULT '',
    details    JSON         NOT NULL DEFAULT (JSON_OBJECT()),
    lifecycle_rev BIGINT NOT NULL DEFAULT 0,
    KEY idx_cp_audit_account_lifecycle_rev (account_id, lifecycle_rev),
    INDEX idx_cp_audit_account (account_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
ALTER TABLE cp_audit_logs ADD COLUMN lifecycle_rev BIGINT NOT NULL DEFAULT 0;
-- END CONTROL PLANE

-- Protected workspace-sync registry
CREATE TABLE IF NOT EXISTS code_workspace_sync_roots (
    account_id       VARCHAR(128) NOT NULL,
    root_id          VARCHAR(128) NOT NULL,
    state            JSON         NOT NULL DEFAULT (JSON_OBJECT()),
    lease_owner      VARCHAR(128) NULL,
    lease_expires_at DATETIME(6)  NULL,
    created_at       DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at       DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (account_id, root_id),
    INDEX idx_workspace_sync_due (account_id, lease_expires_at, updated_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS code_workspace_sync_accounts (
    account_id VARCHAR(128) NOT NULL PRIMARY KEY
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TRIGGER trg_remember_workspace_sync_account AFTER INSERT ON code_workspace_sync_roots
FOR EACH ROW
BEGIN
    INSERT IGNORE INTO code_workspace_sync_accounts (account_id) VALUES (NEW.account_id);
END;

INSERT IGNORE INTO code_workspace_sync_accounts (account_id)
SELECT DISTINCT account_id FROM code_workspace_sync_roots;

CREATE TABLE IF NOT EXISTS outbox_known_accounts (
    account_id VARCHAR(128) NOT NULL PRIMARY KEY
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TRIGGER trg_remember_outbox_account AFTER INSERT ON outbox_events
FOR EACH ROW
BEGIN
    INSERT IGNORE INTO outbox_known_accounts (account_id) VALUES (NEW.account_id);
END;

INSERT IGNORE INTO outbox_known_accounts (account_id)
SELECT DISTINCT account_id FROM outbox_events;

-- Agent lifecycle traces
CREATE TABLE IF NOT EXISTS trace_events (
    event_id    VARCHAR(64)  NOT NULL,
    uri         VARCHAR(512) NOT NULL PRIMARY KEY,
    account_id  VARCHAR(128) NOT NULL,
    owner_space VARCHAR(191) NOT NULL,
    agent_id    VARCHAR(128) NOT NULL,
    session_id  VARCHAR(128) NOT NULL,
    hook_type   VARCHAR(64)  NOT NULL,
    event_index BIGINT       NOT NULL AUTO_INCREMENT,
    event_time  DATETIME(6)  NOT NULL,
    content     JSON         NOT NULL DEFAULT (JSON_OBJECT()),
    abstract    LONGTEXT     NOT NULL DEFAULT (''),
    overview    LONGTEXT     NOT NULL DEFAULT (''),
    created_at  DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    UNIQUE KEY idx_trace_events_index (event_index),
    UNIQUE KEY uq_trace_events_account_event (account_id, event_id),
    INDEX idx_trace_events_session (account_id, owner_space, agent_id, session_id, event_index),
    INDEX idx_trace_events_hook_time (account_id, hook_type, event_time DESC),
    INDEX idx_trace_events_agent_time (account_id, agent_id, event_time DESC)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS trace_sessions (
    turn_id               VARCHAR(64)  NOT NULL,
    uri                   VARCHAR(512) NOT NULL PRIMARY KEY,
    account_id            VARCHAR(128) NOT NULL,
    owner_space           VARCHAR(191) NOT NULL,
    agent_id              VARCHAR(128) NOT NULL,
    session_id            VARCHAR(128) NOT NULL,
    started_at            DATETIME(6)  NOT NULL,
    ended_at              DATETIME(6)  NOT NULL,
    event_count           INT          NOT NULL DEFAULT 0,
    abstract              LONGTEXT     NOT NULL DEFAULT (''),
    overview              LONGTEXT     NOT NULL DEFAULT (''),
    content               JSON         NOT NULL DEFAULT (JSON_ARRAY()),
    metadata              JSON         NOT NULL DEFAULT (JSON_OBJECT()),
    status                VARCHAR(16)  NOT NULL DEFAULT 'finalized',
    stop_event_index      BIGINT       NOT NULL,
    prev_stop_event_index BIGINT       NULL,
    created_at            DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at            DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    UNIQUE KEY uq_trace_sessions_account_turn (account_id, turn_id),
    INDEX idx_trace_sessions_session (account_id, session_id, stop_event_index),
    INDEX idx_trace_sessions_time (account_id, ended_at DESC)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS trace_session_events (
    account_id   VARCHAR(128) NOT NULL,
    evidence_uri VARCHAR(512) NOT NULL,
    ordinal      BIGINT       NOT NULL,
    event        JSON         NOT NULL DEFAULT (JSON_OBJECT()),
    PRIMARY KEY (account_id, evidence_uri, ordinal),
    INDEX idx_trace_session_events_uri (evidence_uri),
    CONSTRAINT fk_trace_session_events_uri
        FOREIGN KEY (evidence_uri) REFERENCES trace_sessions(uri) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

-- Skill sedimentation candidates & evidence
CREATE TABLE IF NOT EXISTS skill_candidates (
    candidate_id     VARCHAR(512) NOT NULL PRIMARY KEY,
    account_id       VARCHAR(128) NOT NULL,
    agent_id         VARCHAR(128) NOT NULL,
    capability_key   VARCHAR(128) NULL,
    state            VARCHAR(16)  NOT NULL DEFAULT 'pending',
    assessment       JSON         NOT NULL DEFAULT (JSON_OBJECT()),
    attempts         INT          NOT NULL DEFAULT 0,
    compile_attempts INT          NOT NULL DEFAULT 0,
    next_attempt_at  DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    lease_owner      VARCHAR(128) NULL,
    lease_until      DATETIME(6)  NULL,
    skill_uri        VARCHAR(512) NULL,
    consumed_at      DATETIME(6)  NULL,
    error            LONGTEXT     NULL,
    created_at       DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at       DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    CHECK (state IN ('pending', 'processing', 'assessed', 'consumed', 'skipped', 'held')),
    UNIQUE KEY uq_skill_candidates_account_candidate (account_id, candidate_id),
    INDEX idx_skill_candidates_pending (account_id, state, next_attempt_at, created_at),
    INDEX idx_skill_candidates_capability (account_id, agent_id, capability_key, state, next_attempt_at, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS skill_candidate_evidence (
    id            BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,
    account_id    VARCHAR(128) NOT NULL,
    candidate_id  VARCHAR(512) NOT NULL,
    evidence_uri  VARCHAR(512) NOT NULL,
    evidence_type VARCHAR(32)  NOT NULL DEFAULT 'trace',
    session_id    VARCHAR(128) NOT NULL,
    created_at    DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    evidence_pk   CHAR(64) CHARACTER SET ascii COLLATE ascii_bin
        GENERATED ALWAYS AS (
            SHA2(
                CONCAT(
                    OCTET_LENGTH(account_id), ':', account_id, '|',
                    OCTET_LENGTH(candidate_id), ':', candidate_id, '|',
                    OCTET_LENGTH(evidence_uri), ':', evidence_uri
                ),
                256
            )
        ) VIRTUAL,
    UNIQUE KEY uq_skill_candidate_evidence (evidence_pk),
    INDEX idx_skill_candidate_evidence_fk (account_id, candidate_id),
    INDEX idx_skill_candidate_evidence_uri (account_id, evidence_uri),
    INDEX idx_skill_candidate_evidence_session (account_id, session_id),
    CONSTRAINT fk_skill_candidate_evidence_candidate
        FOREIGN KEY (account_id, candidate_id)
        REFERENCES skill_candidates(account_id, candidate_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS skill_example_evidence (
    id           BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,
    account_id   VARCHAR(128) NOT NULL,
    skill_uri    VARCHAR(512) NOT NULL,
    example_id   VARCHAR(64)  NOT NULL,
    example_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    evidence_uri VARCHAR(512) NOT NULL,
    session_id   VARCHAR(128) NOT NULL,
    created_at   DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    example_pk   CHAR(64) CHARACTER SET ascii COLLATE ascii_bin
        GENERATED ALWAYS AS (
            SHA2(
                CONCAT(
                    OCTET_LENGTH(account_id), ':', account_id, '|',
                    OCTET_LENGTH(skill_uri), ':', skill_uri, '|',
                    OCTET_LENGTH(example_id), ':', example_id, '|',
                    OCTET_LENGTH(example_hash), ':', example_hash, '|',
                    OCTET_LENGTH(evidence_uri), ':', evidence_uri
                ),
                256
            )
        ) STORED,
    UNIQUE KEY uq_skill_example_evidence_pk (example_pk),
    INDEX idx_skill_example_evidence_sessions (account_id, skill_uri(255), example_id, example_hash, session_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS skill_work_accounts (
    account_id VARCHAR(128) NOT NULL PRIMARY KEY,
    updated_at DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

-- Memory Credits Billing & Dual-Ledger Metering
CREATE TABLE IF NOT EXISTS billing_rate_cards (
    rate_card_id         VARCHAR(64)  NOT NULL,
    version              INT          NOT NULL,
    card_kind            VARCHAR(16)  NOT NULL,
    meter_key            VARCHAR(64)  NOT NULL,
    match_provider       VARCHAR(64)  NOT NULL DEFAULT '*',
    match_model          VARCHAR(128) NOT NULL DEFAULT '*',
    base_milli_credits   BIGINT       NOT NULL DEFAULT 0,
    unit_step            BIGINT       NOT NULL DEFAULT 1,
    step_milli_credits   BIGINT       NOT NULL DEFAULT 0,
    internal_cost_micros BIGINT       NOT NULL DEFAULT 0,
    currency             VARCHAR(8)   NOT NULL DEFAULT 'USD',
    effective_from       DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    effective_to         DATETIME(6)  NULL,
    CHECK (card_kind IN ('credit_rule', 'internal_cost')),
    CHECK (base_milli_credits >= 0),
    CHECK (unit_step >= 1),
    CHECK (step_milli_credits >= 0),
    CHECK (internal_cost_micros >= 0),
    PRIMARY KEY (rate_card_id, version, card_kind, meter_key, match_provider, match_model)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

ALTER TABLE billing_rate_cards ADD COLUMN metric VARCHAR(16)
    CHECK (metric IN ('calls', 'chars', 'duration_ms', 'events'));
ALTER TABLE billing_rate_cards ADD COLUMN label VARCHAR(128);
ALTER TABLE billing_rate_cards ADD COLUMN quota_exempt BOOLEAN;
ALTER TABLE billing_rate_cards ADD COLUMN pricing_version INT;

CREATE TABLE IF NOT EXISTS billing_rate_catalog (
    catalog_id SMALLINT NOT NULL PRIMARY KEY CHECK (catalog_id = 1),
    revision BIGINT NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS billing_pending_rate_cards (
    batch_id             BIGINT       NOT NULL AUTO_INCREMENT,
    preserve_version     BOOLEAN      NOT NULL,
    rate_card_id         VARCHAR(64)  NOT NULL,
    version              INT          NOT NULL,
    card_kind            VARCHAR(16)  NOT NULL,
    meter_key            VARCHAR(64)  NOT NULL,
    match_provider       VARCHAR(64)  NOT NULL DEFAULT '*',
    match_model          VARCHAR(128) NOT NULL DEFAULT '*',
    base_milli_credits   BIGINT       NOT NULL DEFAULT 0,
    unit_step            BIGINT       NOT NULL DEFAULT 1,
    step_milli_credits   BIGINT       NOT NULL DEFAULT 0,
    internal_cost_micros BIGINT       NOT NULL DEFAULT 0,
    currency             VARCHAR(8)   NOT NULL DEFAULT 'USD',
    effective_from       DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    effective_to         DATETIME(6)  NULL,
    metric               VARCHAR(16),
    label                VARCHAR(128),
    quota_exempt         BOOLEAN,
    pricing_version      INT,
    audit_log_id         VARCHAR(36),
    CHECK (card_kind IN ('credit_rule', 'internal_cost')),
    CHECK (base_milli_credits >= 0),
    CHECK (unit_step >= 1),
    CHECK (step_milli_credits >= 0),
    CHECK (internal_cost_micros >= 0),
    CHECK (metric IN ('calls', 'chars', 'duration_ms', 'events')),
    PRIMARY KEY (batch_id, rate_card_id, version, card_kind, meter_key, match_provider, match_model),
    CONSTRAINT fk_bp_rc_audit_log FOREIGN KEY (audit_log_id) REFERENCES cp_audit_logs(log_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS billing_expired_rate_card_batches (
    batch_id BIGINT NOT NULL PRIMARY KEY,
    version INT NOT NULL,
    expired_rule_count INT NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS billing_rate_card_versions (
    rate_card_id VARCHAR(64) NOT NULL,
    card_kind VARCHAR(16) NOT NULL,
    version INT NOT NULL,
    PRIMARY KEY (rate_card_id, card_kind)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS billing_credit_events (
    event_id          VARCHAR(36)  NOT NULL PRIMARY KEY,
    idempotency_key   VARCHAR(256) NOT NULL,
    occurred_at       DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    account_id        VARCHAR(128) NOT NULL,
    user_id           VARCHAR(128) NOT NULL DEFAULT '',
    agent_id          VARCHAR(128) NOT NULL DEFAULT '',
    session_id        VARCHAR(128) NOT NULL DEFAULT '',
    trace_id          VARCHAR(64)  NOT NULL DEFAULT '',
    transport         VARCHAR(24)  NOT NULL DEFAULT 'http',
    stage             VARCHAR(48)  NOT NULL,
    meter_key         VARCHAR(64)  NOT NULL,
    billing_mode      VARCHAR(24)  NOT NULL DEFAULT 'managed',
    input_units       BIGINT       NOT NULL DEFAULT 0,
    unit_name         VARCHAR(24)  NOT NULL DEFAULT 'call',
    milli_credits     BIGINT       NOT NULL DEFAULT 0,
    rate_card_version INT          NOT NULL DEFAULT 1,
    metadata          JSON         NOT NULL DEFAULT (JSON_OBJECT()),
    CHECK (input_units >= 0),
    CHECK (milli_credits >= 0),
    UNIQUE KEY uq_bce_acct_idem (account_id, idempotency_key),
    INDEX idx_bce_acct_time (account_id, occurred_at DESC),
    INDEX idx_bce_acct_user (account_id, user_id, occurred_at DESC),
    INDEX idx_bce_trace (account_id, trace_id),
    INDEX idx_bce_acct_meter_event (account_id, meter_key, event_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS billing_trace_ids (
    account_id VARCHAR(128) NOT NULL,
    trace_hash VARCHAR(32) NOT NULL,
    PRIMARY KEY (account_id, trace_hash)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS billing_trace_totals (
    account_id VARCHAR(128) NOT NULL,
    scope_key VARCHAR(64) NOT NULL,
    rate_card_version INT NOT NULL,
    input_units BIGINT NOT NULL,
    milli_credits BIGINT NOT NULL,
    PRIMARY KEY (account_id, scope_key, rate_card_version)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS billing_internal_cost_events (
    event_id             VARCHAR(36)  NOT NULL PRIMARY KEY,
    idempotency_key      VARCHAR(256) NOT NULL,
    occurred_at          DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    account_id           VARCHAR(128) NOT NULL,
    user_id              VARCHAR(128) NOT NULL DEFAULT '',
    agent_id             VARCHAR(128) NOT NULL DEFAULT '',
    session_id           VARCHAR(128) NOT NULL DEFAULT '',
    trace_id             VARCHAR(64)  NOT NULL DEFAULT '',
    stage                VARCHAR(48)  NOT NULL,
    provider             VARCHAR(64)  NOT NULL DEFAULT '',
    model                VARCHAR(128) NOT NULL DEFAULT '',
    token_kind           VARCHAR(32)  NOT NULL,
    tokens               BIGINT       NOT NULL DEFAULT 0,
    local_cache_hit      BOOLEAN      NOT NULL DEFAULT FALSE,
    estimated            BOOLEAN      NOT NULL DEFAULT FALSE,
    internal_cost_micros BIGINT       NOT NULL DEFAULT 0,
    currency             VARCHAR(8)   NOT NULL DEFAULT 'USD',
    rate_card_version    INT          NOT NULL DEFAULT 1,
    metadata             JSON         NOT NULL DEFAULT (JSON_OBJECT()),
    CHECK (tokens >= 0),
    CHECK (internal_cost_micros >= 0),
    UNIQUE KEY uq_bice_acct_idem (account_id, idempotency_key),
    INDEX idx_bice_acct_time (account_id, occurred_at DESC),
    INDEX idx_bice_model_time (model, occurred_at DESC),
    INDEX idx_bice_trace (account_id, trace_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS billing_usage_rollups (
    bucket_start         DATETIME(6)  NOT NULL,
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
    updated_at           DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (bucket_start, granularity, account_id, user_id, agent_id, stage, meter_key),
    INDEX idx_bur_acct_gran_bucket (account_id, granularity, bucket_start DESC)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS billing_storage_snapshots (
    snapshot_hour         DATETIME(6)  NOT NULL,
    account_id            VARCHAR(128) NOT NULL,
    owner_space           VARCHAR(128) NOT NULL DEFAULT '*',
    resource_type         VARCHAR(32)  NOT NULL,
    object_count          BIGINT       NOT NULL DEFAULT 0,
    logical_bytes         BIGINT       NOT NULL DEFAULT 0,
    estimated_index_bytes BIGINT       NOT NULL DEFAULT 0,
    milli_credits         BIGINT       NOT NULL DEFAULT 0,
    created_at            DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (snapshot_hour, account_id, owner_space, resource_type),
    INDEX idx_bss_acct_hour (account_id, snapshot_hour DESC)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS billing_plans (
    plan_id               VARCHAR(64)  NOT NULL PRIMARY KEY,
    name                  VARCHAR(128) NOT NULL,
    billing_mode          VARCHAR(24)  NOT NULL DEFAULT 'managed',
    monthly_milli_credits BIGINT       NOT NULL DEFAULT 0,
    rate_card_id          VARCHAR(64)  NOT NULL DEFAULT 'default',
    quota_policy          JSON         NOT NULL DEFAULT (JSON_OBJECT()),
    is_active             BOOLEAN      NOT NULL DEFAULT TRUE,
    created_at            DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS billing_account_subscriptions (
    account_id            VARCHAR(128) NOT NULL PRIMARY KEY,
    plan_id               VARCHAR(64)  NOT NULL,
    billing_mode          VARCHAR(24)  NOT NULL DEFAULT 'managed',
    status                VARCHAR(24)  NOT NULL DEFAULT 'active',
    milli_credit_balance  BIGINT       NOT NULL DEFAULT 0,
    alert_threshold_pct   INT          NOT NULL DEFAULT 80,
    quota_overrides       JSON         NOT NULL DEFAULT (JSON_OBJECT()),
    webhook_url           VARCHAR(512) NOT NULL DEFAULT '',
    updated_at            DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    INDEX idx_bas_plan_id (plan_id),
    CONSTRAINT fk_bas_plan_id
        FOREIGN KEY (plan_id) REFERENCES billing_plans(plan_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS billing_plan_pricing_history (
    plan_id        VARCHAR(64) NOT NULL,
    effective_from DATETIME(6),
    revision_id    BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    rate_card_id   VARCHAR(64) NOT NULL,
    INDEX idx_bpph_plan_time (plan_id, effective_from, revision_id),
    INDEX idx_bpph_pending (effective_from, revision_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS billing_subscription_pricing_history (
    account_id     VARCHAR(128) NOT NULL,
    effective_from DATETIME(6),
    revision_id    BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    plan_id        VARCHAR(64) NOT NULL,
    billing_mode   VARCHAR(24) NOT NULL,
    INDEX idx_bsph_account_time (account_id, effective_from, revision_id),
    INDEX idx_bsph_pending (effective_from, revision_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS billing_credit_ledger (
    ledger_id           VARCHAR(36)  NOT NULL PRIMARY KEY,
    account_id          VARCHAR(128) NOT NULL,
    idempotency_key     VARCHAR(256) NOT NULL,
    entry_type          VARCHAR(24)  NOT NULL,
    delta_milli_credits BIGINT       NOT NULL,
    balance_after       BIGINT       NOT NULL,
    ref_type            VARCHAR(32)  NOT NULL DEFAULT '',
    ref_id              VARCHAR(128) NOT NULL DEFAULT '',
    note                LONGTEXT     NOT NULL DEFAULT (''),
    created_at          DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    UNIQUE KEY uq_bcl_acct_idem (account_id, idempotency_key),
    INDEX idx_bcl_acct_time (account_id, created_at DESC)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS billing_known_accounts (
    account_id VARCHAR(128) NOT NULL PRIMARY KEY,
    updated_at DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS billing_storage_accounts (
    account_id VARCHAR(128) NOT NULL PRIMARY KEY
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TRIGGER trg_billing_storage_account_nodes_insert AFTER INSERT ON context_nodes FOR EACH ROW
    INSERT IGNORE INTO billing_storage_accounts (account_id) SELECT NEW.account_id WHERE NEW.account_id <> '';
CREATE TRIGGER trg_billing_storage_account_nodes_update AFTER UPDATE ON context_nodes FOR EACH ROW
    INSERT IGNORE INTO billing_storage_accounts (account_id)
    SELECT NEW.account_id WHERE NEW.account_id <> '' AND NEW.account_id <> OLD.account_id;

CREATE TRIGGER trg_billing_storage_account_relations_insert AFTER INSERT ON relation_edges FOR EACH ROW
    INSERT IGNORE INTO billing_storage_accounts (account_id) SELECT NEW.account_id WHERE NEW.account_id <> '';
CREATE TRIGGER trg_billing_storage_account_relations_update AFTER UPDATE ON relation_edges FOR EACH ROW
    INSERT IGNORE INTO billing_storage_accounts (account_id)
    SELECT NEW.account_id WHERE NEW.account_id <> '' AND NEW.account_id <> OLD.account_id;

CREATE TRIGGER trg_billing_storage_account_archives_insert AFTER INSERT ON session_archives FOR EACH ROW
    INSERT IGNORE INTO billing_storage_accounts (account_id) SELECT NEW.account_id WHERE NEW.account_id <> '';
CREATE TRIGGER trg_billing_storage_account_archives_update AFTER UPDATE ON session_archives FOR EACH ROW
    INSERT IGNORE INTO billing_storage_accounts (account_id)
    SELECT NEW.account_id WHERE NEW.account_id <> '' AND NEW.account_id <> OLD.account_id;

CREATE TRIGGER trg_billing_storage_account_events_insert AFTER INSERT ON trace_events FOR EACH ROW
    INSERT IGNORE INTO billing_storage_accounts (account_id) SELECT NEW.account_id WHERE NEW.account_id <> '';
CREATE TRIGGER trg_billing_storage_account_events_update AFTER UPDATE ON trace_events FOR EACH ROW
    INSERT IGNORE INTO billing_storage_accounts (account_id)
    SELECT NEW.account_id WHERE NEW.account_id <> '' AND NEW.account_id <> OLD.account_id;

CREATE TRIGGER trg_billing_storage_account_sessions_insert AFTER INSERT ON trace_sessions FOR EACH ROW
    INSERT IGNORE INTO billing_storage_accounts (account_id) SELECT NEW.account_id WHERE NEW.account_id <> '';
CREATE TRIGGER trg_billing_storage_account_sessions_update AFTER UPDATE ON trace_sessions FOR EACH ROW
    INSERT IGNORE INTO billing_storage_accounts (account_id)
    SELECT NEW.account_id WHERE NEW.account_id <> '' AND NEW.account_id <> OLD.account_id;

CREATE TRIGGER trg_billing_storage_account_session_events_insert AFTER INSERT ON trace_session_events FOR EACH ROW
    INSERT IGNORE INTO billing_storage_accounts (account_id) SELECT NEW.account_id WHERE NEW.account_id <> '';
CREATE TRIGGER trg_billing_storage_account_session_events_update AFTER UPDATE ON trace_session_events FOR EACH ROW
    INSERT IGNORE INTO billing_storage_accounts (account_id)
    SELECT NEW.account_id WHERE NEW.account_id <> '' AND NEW.account_id <> OLD.account_id;

INSERT IGNORE INTO billing_storage_accounts (account_id)
SELECT account_id FROM (
    SELECT account_id FROM context_nodes UNION SELECT account_id FROM relation_edges
    UNION SELECT account_id FROM session_archives UNION SELECT account_id FROM trace_events
    UNION SELECT account_id FROM trace_sessions UNION SELECT account_id FROM trace_session_events
) AS storage_accounts WHERE account_id <> '';

-- Feedback journal and point-in-time, de-identified per-run projection inputs.
CREATE TABLE IF NOT EXISTS feedback_clock (
    account_id VARCHAR(128) NOT NULL,
    watermark BIGINT NOT NULL,
    PRIMARY KEY (account_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

-- Removing the active generation invalidates in-flight observations, including on session ID reuse.
CREATE TABLE IF NOT EXISTS feedback_sessions (
    account_id VARCHAR(128) NOT NULL,
    owner_space VARCHAR(191) NOT NULL,
    session_id VARCHAR(128) NOT NULL,
    generation VARCHAR(32) NOT NULL,
    PRIMARY KEY (account_id, owner_space, session_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS feedback_log (
    account_id VARCHAR(128) NOT NULL,
    owner_space VARCHAR(191) NOT NULL,
    agent_id VARCHAR(128) NOT NULL,
    scope_id VARCHAR(64) NOT NULL,
    session_id VARCHAR(128) NOT NULL,
    run_id VARCHAR(191) NOT NULL,
    kind VARCHAR(16) NOT NULL,
    entry_key VARCHAR(64) NOT NULL,
    event_key VARCHAR(64) NOT NULL,
    seq BIGINT NOT NULL,
    payload JSON NOT NULL,
    UNIQUE (account_id, scope_id, entry_key),
    UNIQUE (account_id, scope_id, event_key),
    PRIMARY KEY (account_id, seq),
    INDEX idx_feedback_log (account_id, scope_id, run_id, seq)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE INDEX idx_feedback_session ON feedback_log (account_id, owner_space, session_id, scope_id);
CREATE INDEX idx_feedback_retrieval ON feedback_log
    (account_id, scope_id, (CAST(payload->>'$.retrieval_id' AS CHAR(191)) COLLATE utf8mb4_0900_bin));

CREATE TABLE IF NOT EXISTS feedback_utility_history (
    account_id VARCHAR(128) NOT NULL,
    agent_id VARCHAR(128) NOT NULL,
    access_id VARCHAR(64) NOT NULL,
    scope_id VARCHAR(64) NOT NULL,
    run_key VARCHAR(64) NOT NULL,
    seq BIGINT NOT NULL,
    payload JSON,
    PRIMARY KEY (account_id, seq),
    INDEX idx_feedback_utility_history (account_id, access_id, run_key, seq)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS feedback_dependencies (
    account_id VARCHAR(128) NOT NULL,
    owner_space VARCHAR(191) NOT NULL,
    agent_id VARCHAR(128) NOT NULL,
    scope_id VARCHAR(64) NOT NULL,
    ref_key VARCHAR(64) NOT NULL,
    seq BIGINT NOT NULL,
    PRIMARY KEY (account_id, ref_key, seq),
    INDEX idx_feedback_dependencies (account_id, scope_id, seq)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS feedback_revocations (
    account_id VARCHAR(128) NOT NULL,
    owner_space VARCHAR(191) NOT NULL,
    agent_id VARCHAR(128) NOT NULL,
    scope_id VARCHAR(64) NOT NULL,
    session_id VARCHAR(128) NOT NULL,
    source_hash VARCHAR(64) NOT NULL,
    PRIMARY KEY (account_id, scope_id, source_hash)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE INDEX idx_feedback_revocations_owner ON feedback_revocations (account_id, owner_space, agent_id, source_hash);
