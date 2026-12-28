# Design note

Stack: Python 3.12, FastAPI, asyncpg with plain SQL, Postgres. No ORM and no Redis: Postgres holds all shared state, so there is one source of truth and it survives a restart. One gateway instance is assumed.

## 1. Data model

- `tools`: name (PK), url, input_schema, output_schema, filters (JSON config), max_concurrency, timeout_ms, retry_safe (required), risk_level (required), default_allowed, breaker_failures, breaker_open_until, probe_call_id, credential_id
- `tool_credentials`: id (PK, the version), tool, header, secret_encrypted
- `permissions`: (agent_id, tool) PK, allowed. A rule overrides the tool's `default_allowed`; with neither, the answer is 403. Set through an admin endpoint.
- `calls`: id (PK), agent_id, tool, idempotency_key, input_hash, masked input, state, attempts, result, error, filter actions, outcome_unknown, holds_slot, pending_input, approval_expires_at, admitted_at, finished_at. **UNIQUE (agent_id, idempotency_key)**
- `audit_log`: seq (PK), call_id, agent_id, tool, masked input, outcome, detail, approver, masked output, attempts, filter actions, timestamps, prev_hash (UNIQUE), hash
- `approvers`: name (PK), token_hash (UNIQUE)
- `audit_head`: a single row with the last seq, its hash, and an HMAC of both
- `audit_checkpoint`: a single row, like the head: the last record that a check found intact
- `audit_checks`: mode (PK), checked_at, report. The latest automatic checks

## 2. Rate limit

- Sliding window: count the calls admitted for this agent and tool in the last 60 s. A fixed window would allow up to 20 calls around its boundary.
- Exact under load: take a Postgres advisory lock per (agent, tool), count, then admit, all in one transaction. Use the clock time read after getting the lock.
- Counts come from `calls`, so they are still right after a restart.
- Only admitted calls use quota. Replays, rejected calls and retries do not.

## 3. No double runs

- States: `pending -> running -> succeeded | failed`. A destructive call starts as `pending_approval`, then becomes `pending` or `rejected`. A call returns to `pending` while it waits to retry, so `running` always means an attempt may have reached the tool.
- Every call must carry an idempotency key, chosen by the agent. An optional key would leave a payment unprotected when an agent forgets it.
- The unique constraint decides who owns a key. The winner runs the tool; a duplicate waits for the final state and returns the same stored result.
- Same key with different input: 409, because returning the old result would hide an agent bug. We compare a hash of the tool name and the input with its JSON keys sorted. A key belongs to one agent.
- A call rejected before admission (429, 503) does not use up its key, so the agent can try again with it.
- The `running` state is committed **before** the tool is contacted. On startup, unfinished calls are marked `failed`; if an attempt was in flight, `outcome_unknown = true`.
- Startup recovery is only safe with one gateway, so a database lock stops a second one from starting on the same database.
- Why not re-run: we cannot tell whether the tool acted. A reported unknown is safer than a second delete or payment.
- Retries: up to 3 attempts, with exponential backoff and jitter. Each tool must declare `retry_safe` when registered; there is no default, so its owner has to decide.
  - Could not connect (request never sent): always retry.
  - Timeout, dropped connection or 5xx: retry only if `retry_safe` is true. Otherwise stop with `failed` and `outcome_unknown = true`, because a payment may already have gone through.
  - Tool 4xx: never retry.
- This is a deliberate departure from "retry every 5xx and timeout": for critical actions, an honest unknown beats a double payment. To try again, the agent checks the tool's own system, then sends a new key.
- Every attempt sends the call ID as `Idempotency-Key`, so a tool can block duplicates. A tool wrongly marked `retry_safe` could still run twice.
- Next improvement: an optional `status_url` per tool, looked up by call ID. Done: save the result. Processing: wait. Definitely failed: retry. Not found or no answer: stay unknown, since the first request may still be on its way.

## 4. Audit chain

- hash = SHA-256(previous hash + canonical JSON of every field in the record)
- Writers lock the `audit_head` row, append, then update the head. This gives one writer at a time and no forks; UNIQUE prev_hash is a second guard.
- A call's final state and its audit record commit in the same transaction. Rejected calls are audited too.
- `/audit/verify` recomputes the chain and reports the first edited or missing record. The head HMAC, keyed from the environment, exposes deletion of the newest records.
- Personal data: emails and phone numbers are masked in the audit log, always. The result in `calls` is masked too, unless the admin turns masking off for that tool.
- If the head is changed or deleted, the gateway keeps working but never signs it again, so the evidence stays.
- Repeats of a key add no record: it is the same call. Malformed requests (400) and missing identity (401) are only in the logs.
- Known limits: someone with the HMAC key, or who puts back an old signed head with its matching log (or wipes both), is not caught. Catching that needs a copy of the head outside this database.

## 5. Concurrency

- Cap: under a lock on the tool row, count calls with `holds_slot` and admit only below the maximum. When full, return 503 with `Retry-After`. No queue, because queues hide overload and hold connections open.
- Breaker: opens after 5 failed attempts in a row, cools down for 10 s, then lets one probe through. Success closes it; failure reopens it. A tool 4xx does not count as a failure.
- A retry gives up its slot during backoff, then must get a slot and pass the breaker again. If the tool is full at that moment, it counts as a failed attempt.
- After a crash, startup recovery clears slots and any unfinished probe.
- Known limits: a tool that keeps working after we time out no longer holds a slot, so it can briefly do more than its cap. Under many parallel calls, a tool that fails 30% of the time can reach 5 failures in a row by chance and open the circuit.

## 6. Safety filters

- Each filter is one function plus one line in a list. A tool's `filters` JSON changes its mode (block, flag, off), so changes need no code.
- Suspicious input is blocked by default, before the tool runs. A document search tool can be set to `flag`, because such text may be a normal search there.
- Hostile output, including "ignore previous instructions", is also blocked by default: a warning might not stop an agent from obeying text it can still read. The tool has already run by then, so the error says so.
- If a filter raises an error, the call is denied. Every block, flag or change is audited with the filter name and reason.
- We use our own patterns, not a detection library: fast, testable and explainable. They miss reworded attacks. In production I would add a dedicated detection model, and still rely on permissions and human approval, because no detector catches everything.

| Filter | OWASP risk | Misses |
|---|---|---|
| Size limit (always on) | Unbounded consumption | Small inputs that are expensive for the tool |
| URL guard | SSRF | DNS that changes after our check, redirects the tool follows, internal names without a scheme |
| Injection check | Injection | Unusual encodings and patterns; also blocks some harmless text |
| Personal-data masking | Sensitive information disclosure | Names, addresses, phone numbers without separators |
| Output size and shape | Unsafe consumption of APIs | Harmful content of the right shape; any shape passes if the tool has no `output_schema` |
| Prompt injection | Prompt injection | Reworded, translated or encoded instructions |

## 7. Order of checks

1. Size and nesting: cheapest, and protects everything after it
2. Agent, tool and permission: an agent without access learns nothing about the schema
3. Known idempotency key: a repeat gets its original result, whatever has changed in the tool since, and costs no quota
4. Schema
5. Input filters
6. Rate limit, after checking the key once more under the lock
7. Breaker, then cap
8. For a destructive tool, wait for a person. The breaker and cap (step 7) are then checked at approval instead, so a waiting call holds no slot
9. Tool call with retries, output filters, then save and audit

Steps 6 and 7 are one transaction, so a rejection leaves no half-admitted call.

## 8. Features 9-13

**Built: 10, human approval**

- Approval is a state of the call, not a separate table, so one row lock settles two decisions at once, or a decision and the expiry.
- Each approver has their own token, created by the admin. The database keeps only its hash. The name in the audit log comes from the token, so it cannot be made up, and the admin token cannot approve. The agent that made the call is refused, and that is audited.
- Permission, breaker and cap are checked again at approval, because they may have changed since.
- The audit log and `calls.input` are masked, but the tool needs the real input. It is kept in `pending_input` only until the decision.
- A waiting call survives a crash. Calls that expire while the gateway is down are rejected after it starts.
- Known limits: approver tokens do not expire on their own, and the admin can create approvers, so the admin must be trusted.

**Built: 11, tool credentials**

- Encrypted with a known library (Fernet from `cryptography`); the key is in the environment. A hash would not work here, because the tool needs the real API key.
- Replacing a key adds a version and switches the tool to it in one transaction. A call reads its key once, when it starts, so its retries use the same one. An approved call starts at its approval.
- The key is removed from the tool's answer before anything is stored or returned.
- If it cannot be decrypted, the call fails and the tool is not called.
- Known limits: a tool can return the key in a changed form, such as reversed. Old versions stay in the database, encrypted.

**Built: 12, audit log at scale**

- **Pages** start after the last seq the reader saw, not after a row count, so new records cannot move them. A seq is given out under the head lock, which is held until commit, so a lower number never appears after a higher one.
- **Fast check:** starts at a signed checkpoint and reads only newer records. With 1,000,000 records: 7.2 s for a full check, 0.002 s for a fast one.
- The checkpoint is signed differently from the head, so a copied head signature is refused. If the checkpoint or its record is not genuine, the fast check starts from the beginning.
- **Known limit:** the fast check misses changes before the checkpoint. So the gateway runs a fast check every minute and a full one every 24 hours. The times are stored, so a restart does not reset them.
- The daily check runs 24 hours after the last one, not at a fixed hour of the night.

**Built: 13, performance target**

- 200 calls a second for 5 minutes: 60,000 calls, no errors, 95% within 8.9 ms, memory flat at 75 MB. Details are in the README.
- I expected the audit lock to slow down first. It was the gateway's CPU: 54% at 200 calls a second, 98% at 400. Lock waits only showed up at 400.

Not built. This is how feature 9 would fit:

- Background calls: the same `calls` table plus a worker. A `webhook_deliveries` table holds a fixed delivery ID, attempts and next_attempt_at.

## 9. Not building

- Cut on purpose: 9 (background calls), the largest feature. It depends on the core being right.
- No real authentication, UI or multiple gateway instances.

## Changes during the day

- **Retries:** first I planned to retry every timeout. Now each tool declares `retry_safe`, because a retried payment could be sent twice.
- **Default tools:** an agent may use the default tools plus those the admin allowed for it. A tool is only a default if the admin says so, because even a read tool can expose personal data.
- **Hostile output:** the plan was to flag "ignore previous instructions". It is now blocked by default.
- **Approvals:** planned as a separate table, built as a state of the call, which is simpler and needs only one lock.
- **Approver tokens:** at first approvers shared the admin token and typed their name. Now each has their own token.
- **Order of checks:** a known key is now looked up before the schema and filters. Before, a repeat could be refused because the tool had changed.
- **One gateway only:** added a database lock, because crash recovery would close the running calls of a second gateway.

## What I've proven

Run all tests with `docker compose run --rm --build tests`. The check numbers are from the build spec.

| # | Feature | Points | Proved by | Checks |
|---|---|---|---|---|
| 1 | Tool registry | 4 | `tests/test_registry.py` | 8 |
| 2 | Policy engine | 10 | `tests/test_policy.py` | 1, 9 |
| 3 | Idempotency | 10 | `tests/test_idempotency.py` | 2 |
| 4 | Retries | 6 | `tests/test_retries.py` | 3, 4 |
| 5 | Crash safety | 10 | `tests/test_crash.py` | 5 |
| 6 | Tamper-evident audit log | 10 | `tests/test_audit.py` | 6, 7 |
| 7 | Concurrency controls | 10 | `tests/test_concurrency.py` | 10, 11 |
| 8 | Safety filters | 12 | `tests/test_filters.py` | 12, 13, 14, 15 |
| 10 | Human approval | 5 | `tests/test_approvals.py` | 18 |
| 11 | Tool credentials | 5 | `tests/test_credentials.py` | 19 |
| 12 | Audit log at scale | 5 | `tests/test_audit_scale.py`, `tests/test_audit.py` | 20, 21 |
| 13 | Performance target | 5 | `scripts/perf_test.py`, numbers in the README | 22 |
| | **Total** | **92** | | |

- Check 3 runs with the circuit breaker set very high, because a tool that fails 30% of the time can open it by chance.
- To be sure the tests can fail, I removed the rate limit lock, the audit lock, the concurrency lock and the `retry_safe` rule, one at a time. Each time, the matching tests failed.
- Not tested: checks 16 and 17, which belong to feature 9.
