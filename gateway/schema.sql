CREATE TABLE IF NOT EXISTS tools (
    name            text PRIMARY KEY,
    url             text NOT NULL,
    input_schema    jsonb NOT NULL,
    retry_safe      boolean NOT NULL,
    default_allowed boolean NOT NULL,  -- every agent may use it, unless a rule says otherwise
    max_concurrency integer NOT NULL CHECK (max_concurrency > 0),
    timeout_ms      integer CHECK (timeout_ms > 0),  -- NULL: use TOOL_TIMEOUT_MS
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
    id          uuid PRIMARY KEY,
    agent_id    text NOT NULL,
    tool        text NOT NULL REFERENCES tools (name),
    admitted_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS calls_rate_limit ON calls (agent_id, tool, admitted_at);
