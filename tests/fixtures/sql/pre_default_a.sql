-- Storage layout before default-A support (b70f4bb9b). Seed only in a fresh test schema.
CREATE TABLE cp_accounts (
    account_id   VARCHAR(128) PRIMARY KEY,
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    status       VARCHAR(16)  NOT NULL DEFAULT 'active'
);

CREATE TABLE cp_users (
    account_id   VARCHAR(128) NOT NULL,
    user_id      VARCHAR(128) NOT NULL,
    role         VARCHAR(16)  NOT NULL DEFAULT 'user',
    key          VARCHAR(64)  NOT NULL,
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    status       VARCHAR(16)  NOT NULL DEFAULT 'active',
    PRIMARY KEY (account_id, user_id)
);

CREATE TABLE context_nodes (
    uri          VARCHAR(512) PRIMARY KEY,
    account_id   VARCHAR(128) NOT NULL,
    owner_space  VARCHAR(128) NOT NULL,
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

CREATE TABLE session_archives (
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

CREATE TABLE outbox_events (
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

-- Simulate an existing control-plane table with non-null optional fields.
CREATE TABLE cp_agents (
    account_id VARCHAR(128) NOT NULL,
    agent_id VARCHAR(128) NOT NULL,
    owner_user_id VARCHAR(128) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    purpose VARCHAR(32) NOT NULL DEFAULT '',
    provisioning_operation_id VARCHAR(64) NOT NULL DEFAULT '',
    display_name VARCHAR(64) NOT NULL DEFAULT '',
    description VARCHAR(240) NOT NULL DEFAULT '',
    PRIMARY KEY (account_id, agent_id)
);
