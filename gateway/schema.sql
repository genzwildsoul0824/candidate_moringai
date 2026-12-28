CREATE TABLE IF NOT EXISTS tools (
    name            text PRIMARY KEY,
    url             text NOT NULL,
    input_schema    jsonb NOT NULL,
    output_schema   jsonb,                       -- NULL: any shape is accepted
    filters         jsonb NOT NULL DEFAULT '{}', -- filter name -> mode, where not the default
    retry_safe      boolean NOT NULL,
    risk_level      text NOT NULL CHECK (risk_level IN ('read', 'write', 'destructive')),
    default_allowed boolean NOT NULL,  -- every agent may use it, unless a rule says otherwise
    max_concurrency integer NOT NULL CHECK (max_concurrency > 0),
    timeout_ms      integer CHECK (timeout_ms > 0),  -- NULL: use TOOL_TIMEOUT_MS
    -- Circuit breaker, see concurrency.py
    breaker_failures   integer NOT NULL DEFAULT 0,
    breaker_open_until timestamptz,
    probe_call_id      uuid,
    credential_id   bigint,  -- the current version in tool_credentials; NULL: no key
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

-- A rule for one agent and tool. It overrides tools.default_allowed, in either direction.
CREATE TABLE IF NOT EXISTS permissions (
    agent_id text NOT NULL,
    tool     text NOT NULL REFERENCES tools (name),
    allowed  boolean NOT NULL,
    PRIMARY KEY (agent_id, tool)
);

-- One row per admitted call. Rejected calls are never inserted, so they use no quota.
CREATE TABLE IF NOT EXISTS calls (
    id              uuid PRIMARY KEY,
    agent_id        text NOT NULL,
    idempotency_key text NOT NULL,
    input_hash      text NOT NULL,
    input           text NOT NULL,  -- masked JSON, for the audit record
    tool            text NOT NULL REFERENCES tools (name),
    state           text NOT NULL DEFAULT 'pending'
                    CHECK (state IN ('pending_approval', 'pending', 'running',
                                     'succeeded', 'failed', 'rejected')),
    attempts        integer NOT NULL DEFAULT 0,
    result          json,  -- json, not jsonb: keeps the tool's answer exactly, even \u0000
    error           json,
    filter_actions  json NOT NULL DEFAULT '[]',
    outcome_unknown boolean NOT NULL DEFAULT false,
    holds_slot      boolean NOT NULL DEFAULT false,  -- counts towards the tool's cap
    pending_input   text,  -- the real input, kept only while a person decides
    approval_expires_at timestamptz,
    admitted_at     timestamptz NOT NULL,
    finished_at     timestamptz,
    UNIQUE (agent_id, idempotency_key)  -- one key, one run
);
CREATE INDEX IF NOT EXISTS calls_rate_limit ON calls (agent_id, tool, admitted_at);
CREATE INDEX IF NOT EXISTS calls_slots ON calls (tool) WHERE holds_slot;
CREATE INDEX IF NOT EXISTS calls_waiting ON calls (approval_expires_at)
    WHERE state = 'pending_approval';
CREATE INDEX IF NOT EXISTS calls_unfinished ON calls (admitted_at)
    WHERE state IN ('pending', 'running');

-- input and output are text, so the exact characters that were hashed are kept.
CREATE TABLE IF NOT EXISTS audit_log (
    seq         bigint PRIMARY KEY,
    call_id     uuid,          -- NULL: rejected before it became a call
    request_id  text,
    agent_id    text NOT NULL,
    tool        text NOT NULL,
    input       text NOT NULL, -- masked
    outcome     text NOT NULL, -- succeeded | failed | rejected | approved | approval_refused
    detail      text,          -- why it failed or was rejected
    approver    text,          -- the person who approved or rejected the call
    output      text,          -- masked
    filters     text NOT NULL, -- JSON list: what each filter blocked, flagged or masked
    attempts    integer NOT NULL,
    started_at  timestamptz NOT NULL,
    finished_at timestamptz NOT NULL,
    prev_hash   text NOT NULL UNIQUE,
    hash        text NOT NULL
);

-- Exactly one row: the newest record, signed with AUDIT_HMAC_KEY.
CREATE TABLE IF NOT EXISTS audit_head (
    only_row boolean PRIMARY KEY DEFAULT true CHECK (only_row),
    seq      bigint NOT NULL,
    hash     text NOT NULL,
    mac      text NOT NULL
);

-- People who may decide on calls. Only a hash is kept, so a stolen database holds no tokens.
CREATE TABLE IF NOT EXISTS approvers (
    name       text PRIMARY KEY,
    token_hash text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- One row per version of a tool's API key, encrypted with CREDENTIAL_KEY.
CREATE TABLE IF NOT EXISTS tool_credentials (
    id               bigserial PRIMARY KEY,
    tool             text NOT NULL REFERENCES tools (name),
    header           text NOT NULL,
    secret_encrypted bytea NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS audit_by_agent ON audit_log (agent_id, seq);
CREATE INDEX IF NOT EXISTS audit_by_tool ON audit_log (tool, seq);

-- Exactly one row: the last record that a check found intact, signed.
CREATE TABLE IF NOT EXISTS audit_checkpoint (
    only_row boolean PRIMARY KEY DEFAULT true CHECK (only_row),
    seq      bigint NOT NULL,
    hash     text NOT NULL,
    mac      text NOT NULL
);

-- The latest automatic check of each kind: full or fast.
CREATE TABLE IF NOT EXISTS audit_checks (
    mode       text PRIMARY KEY,
    checked_at timestamptz NOT NULL,
    report     json NOT NULL
);
