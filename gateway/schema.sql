CREATE TABLE IF NOT EXISTS tools (
    name            text PRIMARY KEY,
    url             text NOT NULL,
    input_schema    jsonb NOT NULL,
    retry_safe      boolean NOT NULL,
    max_concurrency integer NOT NULL CHECK (max_concurrency > 0),
    timeout_ms      integer CHECK (timeout_ms > 0),  -- NULL: use TOOL_TIMEOUT_MS
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);
