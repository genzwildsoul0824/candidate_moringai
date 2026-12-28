# API spec

Base URL: `http://localhost:8000`. Start everything with `docker compose up --build`.

## Gateway API

### Headers

| Header | Used by | Meaning |
|---|---|---|
| `X-Agent-ID` | Agents, required | Who is calling. 1-128 characters: letters, digits, `. _ : -` |
| `X-Admin-Token` | `/admin/...`, required | The `ADMIN_TOKEN` setting. Local default: `dev-admin-token` |
| `Idempotency-Key` | `POST /calls`, required | Same key, same call. 1-200 visible ASCII characters, chosen by the agent. Belongs to one agent |
| `X-Approver-Token` | `/approvals...`, required | Says which person is deciding. Created by the admin |
| `X-Request-ID` | Anyone, optional | Returned on every response and written on every log line. Created if missing |

### Endpoints

| Method and path | Who | What |
|---|---|---|
| `GET /health` | Anyone | 200 when the gateway and database are up, otherwise 503 |
| `GET /tools` | Agent | Lists the registered tools and whether this agent may use each one |
| `PUT /admin/tools/{name}` | Admin | Registers a tool (201) or replaces its settings (200) |
| `POST /calls` | Agent | Runs a tool and waits for its result |
| `PUT /admin/agents/{agent_id}/tools/{name}` | Admin | Allows or blocks one agent for one tool |
| `GET /calls/{call_id}` | Agent | Looks up one of the agent's own calls |
| `PUT /admin/tools/{name}/credential` | Admin | Sets or replaces the tool's API key |
| `DELETE /admin/tools/{name}/credential` | Admin | New calls are sent without a key |
| `PUT /admin/approvers/{name}` | Admin | Creates an approver, or replaces their token (201) |
| `DELETE /admin/approvers/{name}` | Admin | Removes an approver |
| `GET /approvals` | Approver | Lists the calls that wait for approval |
| `POST /approvals/{call_id}/approve` | Approver | Approves a call, which then runs (202) |
| `POST /approvals/{call_id}/reject` | Approver | Rejects a call (200) |
| `GET /audit` | Admin | Reads the audit log, page by page |
| `GET /audit/verify` | Anyone | Checks the audit chain. `?mode=fast` reads only new records |
| `GET /audit/status` | Anyone | The latest automatic checks |

### Register a tool

```sh
curl -X PUT http://localhost:8000/admin/tools/lookup \
  -H 'X-Admin-Token: dev-admin-token' -H 'Content-Type: application/json' \
  -d '{"url": "http://stubs:9000/echo", "retry_safe": true, "risk_level": "read",
       "input_schema": {"type": "object", "properties": {"customer_id": {"type": "integer"}}, "required": ["customer_id"]}}'
```

| Field | Required | Meaning |
|---|---|---|
| `url` | Yes | Where the gateway sends the call |
| `input_schema` | Yes | JSON Schema, draft 2020-12. `$ref` may only point inside the schema |
| `retry_safe` | Yes | Whether running the tool twice is harmless. If false, a timeout, dropped connection or 5xx is not retried |
| `output_schema` | No | JSON Schema the tool's answer must match. Without it, any shape is accepted |
| `filters` | No | Changes a filter's mode for this tool, for example `{"injection": "flag"}`. See Safety filters |
| `default_allowed` | No, default false | Every agent may use the tool, unless the admin blocks that agent |
| `risk_level` | Yes | `read`, `write` or `destructive`. A destructive call waits for a person's approval |
| `max_concurrency` | No, default 5 | Most calls in flight at once |
| `timeout_ms` | No, default `TOOL_TIMEOUT_MS` | Time limit for one attempt |

These tools are registered at startup: `echo`, `slow`, `flaky`, `people`, `hostile`, `delete-record`. See `seed/tools.json`.

### Give a tool its API key

```sh
curl -X PUT http://localhost:8000/admin/tools/echo/credential \
  -H 'X-Admin-Token: dev-admin-token' -H 'Content-Type: application/json' \
  -d '{"secret": "sk-example-123456"}'
```

- The answer names the tool, header and version, never the key: `{"tool": "echo", "header": "Authorization", "version": 1}`.
- The tool gets it as `Authorization: Bearer <secret>`. With `"header": "X-API-Key"`, it gets the plain secret in that header.
- `secret` is 8-4096 visible ASCII characters.
- **Replace it** by sending the same request with a new secret. Calls already running finish with the old key, including their retries.
- If a tool sends its key back, the agent and the audit log see `[credential]`, with a `credential_guard` entry in `filter_actions`.
- If the key cannot be decrypted, the call fails with reason `credential_unavailable`, and the tool is not called.
- To test it: `POST http://localhost:9000/_config/echo` with `{"leak": true}` makes `echo` send its request headers back. `GET /_stats/echo` shows the headers the tool received.

### Allow or block an agent

```sh
curl -X PUT http://localhost:8000/admin/agents/agent-3/tools/slow \
  -H 'X-Admin-Token: dev-admin-token' -H 'Content-Type: application/json' -d '{"allowed": true}'
```

- An agent may use the default tools plus the tools the admin allowed for it. Anything else is a 403.
- `{"allowed": false}` blocks the agent, even from a default tool.
- At startup, `echo` is a default tool, `agent-1` may use every tool, and `agent-2` may also use `slow` and `flaky`.

### Rate limit

At most `RATE_LIMIT_PER_MINUTE` (default 10) calls per agent per tool in any 60 seconds. Rejected calls do not count.

### List tools

```sh
curl http://localhost:8000/tools -H 'X-Agent-ID: agent-1'
```

### Call a tool

```sh
curl -X POST http://localhost:8000/calls \
  -H 'X-Agent-ID: agent-1' -H 'Idempotency-Key: order-42' -H 'Content-Type: application/json' \
  -d '{"tool": "echo", "input": {"message": "hello"}}'
```

```json
{"call_id": "4c2f...", "tool": "echo", "status": "succeeded", "attempts": 1,
 "outcome_unknown": false, "result": {"echo": {"message": "hello"}}, "error": null,
 "filter_actions": []}
```

- `status` is `pending_approval`, `pending`, `running`, `succeeded`, `failed` or `rejected`.
- **Same key again:** the same status code and body, plus the header `Idempotent-Replayed: true`. The tool does not run again. This holds even if the tool's schema or filters have changed since, but not if the agent has lost its permission (403). In errors, only `request_id` differs. If the first call is still running, the request waits for it, up to `DUPLICATE_WAIT_MS` (default 60 s), then answers 202 with the current state.
- **Same key, different tool or input:** 409.
- A call rejected before it starts (4xx or 503) does not use up its key.

### Retries

- Up to `MAX_ATTEMPTS` (default 3), waiting `RETRY_BASE_MS` (default 200), then twice as long each time, plus up to 50% jitter.
- Could not connect: always retried. Timeout, dropped connection or 5xx: retried only if the tool is `retry_safe`. Tool 4xx: never retried.
- When every attempt has failed, the answer is a 502:

```json
{"error": {"code": "tool_failed", "message": "The tool may or may not have done the work: check before trying again",
           "details": {"reason": "timeout", "tool_status": null}},
 "request_id": "9f1c...", "call_id": "4c2f...", "tool": "slow", "status": "failed",
 "attempts": 1, "outcome_unknown": true, "filter_actions": []}
```

- `reason` is `timeout`, `connection_failed`, `connection_dropped`, `tool_error`, `tool_rejected`, `bad_response`, `output_blocked`, `tool_busy`, `circuit_open`, `credential_unavailable`, `gateway_crashed` or `internal_error`.
- `outcome_unknown: true` means the tool may have done the work. Check the tool's own system, then use a **new** key to try again.

### Look up a call

```sh
curl http://localhost:8000/calls/<call_id> -H 'X-Agent-ID: agent-1'
```

Same body as above, always with a 200. Another agent's call gives a 404.

### Errors

Every error has the same shape. `call_id` is added once a call has started.

```json
{"error": {"code": "invalid_input", "message": "The input does not match the tool's schema",
           "details": [{"field": "message", "message": "'message' is a required property"}]},
 "request_id": "9f1c..."}
```

| Case | Status | `code` |
|---|---|---|
| Malformed request or bad tool registration | 400 | `invalid_request` |
| Missing or bad `X-Agent-ID` | 401 | `agent_id_required` |
| Missing or wrong admin token | 401 | `admin_token_required` |
| Missing or bad `Idempotency-Key` | 400 | `idempotency_key_required` |
| Unknown tool | 404 | `tool_not_found` |
| Unknown call | 404 | `call_not_found` |
| Input does not match the schema | 422 | `invalid_input` |
| Tool failed, after any retries | 502 | `tool_failed` |
| Agent decides on its own call | 403 | `self_approval` |
| Call was rejected, or not approved in time | 403 | `approval_rejected`, `approval_expired` |
| Approving or rejecting a call that no longer waits | 409 | `already_decided`, `approval_expired` |
| Missing or wrong approver token | 401 | `approver_token_required` |
| Unexpected gateway error | 500 | `internal_error` |
| Agent may not use the tool | 403 | `tool_not_allowed` |
| Rate limit reached | 429 | `rate_limited`, with `Retry-After` |
| Same key, different input | 409 | `idempotency_key_reused` |
| Tool at capacity | 503 | `tool_busy`, with `Retry-After` |
| Circuit open | 503 | `circuit_open`, with `Retry-After` |
| Blocked by an input filter | 422 | `blocked_by_filter` |
| Body too large or too deep | 413 | `body_too_large` |
| Tool ran, but its output was blocked | 502 | `output_blocked` |

### Concurrency cap and circuit breaker

- **Cap:** at most `max_concurrency` calls to a tool at once. An extra call gets a 503 `tool_busy` straight away.
- **Breaker:** after `BREAKER_FAILURES` (default 5) failed attempts in a row, calls get a 503 `circuit_open` for `BREAKER_COOLDOWN_MS` (default 10 s). Then one call may test the tool. If it works, the circuit closes; if not, the cooldown starts again.
- Only 5xx, timeouts and connection errors count as failures.
- These 503s use neither the idempotency key nor the rate limit, so the agent can send the same call again later.
- Retries follow both rules. A try that finds the tool full is used up. If the circuit opens, the call ends with a 502 and reason `circuit_open`.
- `attempts` counts only requests that were sent to the tool.
- To test the retries of `flaky` without the breaker, start with `BREAKER_FAILURES=1000 docker compose up`.

### Safety filters

| Filter | Checks | Modes (default first) |
|---|---|---|
| `size_limit` | Request body: 256 KB (`MAX_BODY_BYTES`) and 20 levels (`MAX_JSON_DEPTH`) | Always blocks |
| `url_guard` | Input: internal addresses, names that resolve to them, and schemes other than http and https | `block`, `flag`, `off` |
| `injection` | Input: path traversal, shell and SQL patterns | `block`, `flag`, `off` |
| `output_size` | Output: 1 MB (`MAX_OUTPUT_BYTES`) and the same nesting limit | Always blocks |
| `output_shape` | Output: does it match `output_schema`? | `block`, `flag`, `off` |
| `prompt_injection` | Output: text such as "ignore previous instructions" | `block`, `flag`, `off` |
| `personal_data` | Output: emails and phone numbers become `[email]` and `[phone]` | `mask`, `off` |

- Every action is audited, for example `{"filter": "injection", "action": "flag", "reason": "q: SQL pattern"}`. Actions on an admitted call are also in its response, as `filter_actions`.
- **Input blocked:** 422 `blocked_by_filter`. The tool was not called.
- **Output blocked:** 502 `output_blocked`. **The tool did run**, so do not simply send the call again.
- A filter that crashes blocks the call.
- The audit log is always masked, even for a tool with `personal_data` off.
- A URL whose host cannot be resolved is blocked. To test without DNS, use a public IP such as `http://93.184.215.14/`.

### Human approval

A call to a destructive tool, such as `delete-record`, is not run. It answers 202 with `"status": "pending_approval"` and `approval_expires_at`. A person then decides:

```sh
# 1. Once: the admin creates an approver. The token is shown only now.
curl -X PUT http://localhost:8000/admin/approvers/alice -H 'X-Admin-Token: dev-admin-token'

# 2. The approver sees what is waiting, and decides.
curl http://localhost:8000/approvals -H 'X-Approver-Token: <token>'
curl -X POST http://localhost:8000/approvals/<call_id>/approve -H 'X-Approver-Token: <token>'
```

- Use `/reject` instead of `/approve` to refuse. The agent sees the outcome with `GET /calls/{call_id}`, or by sending the same key again.
- **The agent that made the call cannot decide on it:** 403 `self_approval`, if it sends its `X-Agent-ID`, or a token whose approver has the agent's name.
- Without a valid token: 401 `approver_token_required`. The admin token cannot approve.
- **Nobody decides within `APPROVAL_TTL_MS`** (default 10 minutes): the call is rejected, and the tool never runs. To test it quickly, start with `APPROVAL_TTL_MS=3000 docker compose up`.
- The same key answers 403 `approval_rejected` or `approval_expired` for a rejected call.
- Permission, cap and circuit breaker are checked again at approval. If one of them refuses (403 or 503), the call keeps waiting and can be approved again.
- Approvals, rejections, expiries and refused self-approvals are all audited, with the approver's name.
- `GET /approvals` shows the real, unmasked input, so a person knows what they approve.

### Crash and restart

A call cut off by a gateway crash is closed at the next start as `failed`, with reason `gateway_crashed`. The tool is never called again. `outcome_unknown` is true if the tool may have acted. Send the same key, or look the call up, to see it.

### Audit log

```sh
curl http://localhost:8000/audit/verify
```

Always a 200. `status` says whether the log is intact:

```json
{"status": "ok", "records": 128, "checked": 128, "mode": "full"}
{"status": "broken", "broken_seq": 42, "problem": "edited", "message": "Record 42 was edited", "mode": "full"}
```

- `problem` is `edited`, `missing` (deleted, including the newest records) or `head_changed` (the signed end of the log was changed; `broken_seq` is null).
- Only the first problem is reported.
- One check runs at a time; others wait for it.
- `/audit/verify` reads every record. `/audit/verify?mode=fast` starts at the last signed checkpoint, so it reads only newer records, but **misses changes made before the checkpoint**. Every successful check moves the checkpoint.
- The gateway also checks by itself: fast every `AUDIT_FAST_INTERVAL_S` (default 60), full every `AUDIT_FULL_INTERVAL_S` (default 86400, one day). `GET /audit/status` shows the latest of each, and a problem is written to the log as an error.

**Read the records:**

```sh
curl 'http://localhost:8000/audit?agent_id=agent-1&tool=echo&limit=2' -H 'X-Admin-Token: dev-admin-token'
```

```json
{"records": [{"seq": 1, "agent_id": "agent-1", "...": "..."}, {"seq": 4, "...": "..."}], "next_after": 4, "has_more": true}
```

- Oldest first. For the next page, send the same filters with `after=<next_after>`, until `has_more` is false.
- Filters, all optional: `agent_id`, `tool`, `from` (included) and `to` (not included). Times need a time zone, for example `2026-12-28T10:00:00Z`, and are compared with `finished_at`.
- `limit` is 1-500, default 50.
- To edit or delete a record for a test: `docker compose exec db psql -U gateway -c "UPDATE audit_log SET agent_id = 'x' WHERE seq = 3"`

**What is recorded:**

- Every finished call has one record, and so does every rejection by a check on the call itself. Repeats of a key add none, because it is the same call. Malformed requests (400) and missing identity (401) only appear in the logs.
- Emails and phone numbers are masked before they are stored.

## Tool contract

The gateway sends each attempt as:

```
POST <the tool's url>
Content-Type: application/json
Idempotency-Key: <call_id>
X-Request-ID: <request ID>
Authorization: Bearer <the tool's API key, if it has one>

<the call's input, unchanged>
```

- `Idempotency-Key` is the gateway's call ID, not the agent's key. It stays the same for every retry, so a tool can block duplicates.
- **Success:** any 2xx with a JSON body, which becomes `result`.
- **Failure:** any other status (redirects are not followed), a body that is not JSON, a dropped connection, or no complete answer within `timeout_ms`.

### Stub controls, for tests

Stub tools run at `http://localhost:9000`.

| Request | What it does |
|---|---|
| `GET /_stats/{tool}` | Calls received, their call IDs, and current and peak calls in flight |
| `POST /_config/flaky` | For example `{"failure_rate": 1, "failure_kind": "error"}`. Kinds: `error` (500), `drop`, `reject` (422), `random` |
| `POST /_config/hostile` | For example `{"mode": "injection"}`. Modes: `ok`, `injection`, `oversized`, `wrong_shape`, `random` |
| `POST /_reset` | Clears the counters and restores defaults |

`slow` accepts `{"seconds": 3}`; without it, it takes 1-10 seconds.

## Changelog

- Step 3: health, tool registration, tool listing and basic calls are live.
- Step 4: permissions, default tools and the rate limit are live. `GET /tools` now includes `allowed`.
- Step 5: idempotency, retries and call lookup are live. `Idempotency-Key` is required.
- Step 7: crash recovery, the audit log and `/audit/verify` are live.
- Step 8: safety filters are live. Responses now include `filter_actions`.
- Step 9: the concurrency cap and circuit breaker are live.
- Human approval is live. Registering a tool now needs `risk_level`, and `delete-record` waits for approval.
- Each approver now has their own token. Approvals moved from `/admin/calls/...` to `/approvals/...`, and `X-Approver-ID` is gone.
- Tool credentials are live.
- `GET /audit`, `GET /audit/status` and fast verification are live. `/audit/verify` now also returns `checked` and `mode`.
- Fixed: a repeated key gets its original result even after the tool's settings change.
