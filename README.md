# Agent Tool Gateway

A service that sits between AI agents and the tools they call. It checks every call, makes sure the same call never runs twice, retries when that is safe, asks a person before risky actions, and records everything in an audit log that shows tampering.

**Status:** features 1-8 and 10-13 are built and tested (92 points). Feature 9 is not built.

- [`docs/API.md`](docs/API.md): endpoints, errors and the tool contract
- [`docs/DESIGN.md`](docs/DESIGN.md): how it works, why, and which test proves each feature
- [`docs/AI-LOG.md`](docs/AI-LOG.md): what the AI got wrong and how it was caught

## How to run

You need Docker. This starts the gateway, Postgres and the stub tools:

```sh
docker compose up --build
```

- Gateway: http://localhost:8000 (check `/health`)
- Stub tools: http://localhost:9000
- Postgres: `localhost:5433`

Try a call:

```sh
curl -X POST http://localhost:8000/calls \
  -H 'X-Agent-ID: agent-1' -H 'Idempotency-Key: my-first-call' \
  -H 'Content-Type: application/json' \
  -d '{"tool": "echo", "input": {"message": "hello"}}'
```

Settings are environment variables, listed in `docker-compose.yml` and `gateway/config.py`. The keys and passwords there are for local use only.

If you ran an older version, first run `docker compose down -v`. It deletes the local database, because there are no migrations yet.

## How to test

```sh
docker compose run --rm --build tests
```

- 273 tests, about 40 seconds.
- They use their own databases, gateways and stub tools, so they do not touch the running ones.
- The gateway and stubs are real processes. The crash tests kill the gateway with SIGKILL during a call.

## Decisions and trade-offs

- **After a crash, never run a call again.** We cannot know if the tool acted, so the call ends as `failed` with `outcome_unknown: true`. *Trade-off:* some calls that never reached the tool are also reported this way.
- **Retry only when it is safe.** Each tool must say if it is `retry_safe`. If "send $10 to Bob" times out, a retry could pay twice, so we stop and say we do not know. *Trade-off:* these tools get fewer retries than the brief asks for.
- **Every call needs an idempotency key.** *Trade-off:* a little more work for the agent, but no call is unprotected.
- **Same key, different input: 409.** Returning the old result would hide a bug.
- **Sliding window rate limit.** Never more than 10 calls in any 60 seconds. *Trade-off:* it counts rows for each call, which costs more than a fixed window.
- **Tool full: 503 straight away, no queue.** *Trade-off:* more rejections in short bursts.
- **Tools are blocked by default,** except the basic tools the admin marks as safe for everyone.
- **Suspicious input and hostile output are blocked by default.** The admin can choose `flag` for a tool. *Trade-off:* some harmless text is blocked too.
- **A person approves each destructive call.** Even an agent tricked by hidden text cannot delete anything alone. *Trade-off:* the agent has to wait, and the real input is stored until the decision, because the tool needs it.
- **Tool API keys are encrypted, and removed from tool answers.** Encrypting is not enough, because a tool could send its key back. *Trade-off:* anyone with both the database and `CREDENTIAL_KEY` can read them.
- **Two ways to check the audit log.** The fast check reads only new records, and runs every minute. The full check reads everything, and runs every 24 hours. *Trade-off:* an edit to an old record can go unnoticed for up to a day, unless someone asks for a full check.
- **Our own simple filters, not a detection library.** Fast and easy to explain. *Trade-off:* reworded attacks get through.
- **Everything is in Postgres, and only one gateway can run.** Simple, and it survives a crash. *Trade-off:* no second gateway for more load or for backup.

## What I cut, and why

I chose to prove the core well instead of building everything halfway.

- **9. Background calls and webhooks:** the largest one, and it needs its own crash tests.
- **Status check before a retry:** ask the tool "did my call work?" instead of reporting unknown.

## Performance numbers

**200 calls a second for 5 minutes, all checks on:** the target is met.

| | Target | Measured |
|---|---|---|
| Calls a second | 200 | 200 (60,000 calls) |
| Time for 95% of calls | under 50 ms | 8.9 ms |
| Time for 50% / 99% / the slowest | - | 7.3 / 12.2 / 300 ms |
| Errors | 0 | 0 |
| Gateway memory | flat | 70 MB at the start, 75 MB after 2 minutes, then no change |

- **How:** `scripts/perf_test.py` sends calls to `echo`, which answers at once. It uses 1,500 agents, because of the limit of 10 calls a minute, and raises the tool's cap to 1,000.
- **The times are for the whole call,** including the few milliseconds of the tool, so the gateway adds a little less than this.
- Everything ran on one laptop in Docker: the test, the gateway, the tool and Postgres.
- **What slows down first:** the gateway's CPU. It is one Python process, so it can use one core. The two higher rates ran for only 15 seconds each:

| Calls a second | 95% of calls | Gateway CPU |
|---|---|---|
| 200 | 8.9 ms | 54% |
| 300 | 10.4 ms | 78% |
| 400 | 131 ms | 98% |

- At 400, calls also start to wait for each other's database locks.
- I did not find out what caused the single slowest call (300 ms).

Repeat it with `docker compose run --rm --build tests python scripts/perf_test.py --rate 200 --seconds 300`.

**Checking an audit log of 1,000,000 records,** measured once on my laptop, with the gateway's own check code and Postgres in Docker:

| Check | Time |
|---|---|
| Full: every record | 7.2 s |
| Fast: nothing new | 0.002 s |
| Fast: 1,000 new records | 0.009 s |

Repeat it with `docker compose run --rm --build tests python scripts/audit_benchmark.py 1000000`.

## What I'd do before production

- **Real authentication.** Today an agent is only a header, so one agent can pretend to be another.
- **A real login for approvers,** such as company accounts. Today each one has a secret token that never expires, though the admin can replace or delete it.
- **Encryption for input that waits for approval.** Tool API keys are already encrypted.
- **A dedicated model to detect prompt injection.** Permissions and approval stay, because no detector catches everything.
- **Protect outgoing traffic.** The URL guard checks an address once, but the tool looks it up again later. Tools should run behind a network rule that blocks internal addresses.
- **Keep a copy of the audit log's signed end outside the database,** so putting back an old copy of the database is noticed too.
- **More than one gateway,** with crash recovery that knows which gateway owns each call.
- **Secrets from a secret manager,** changing `CREDENTIAL_KEY` without entering every API key again, database migrations, and cleaning up old calls.
- **Metrics and alerts,** for example when a circuit opens or the audit check fails. Today the time per tool is only in the logs.
- **A load test on real servers,** with slow tools and larger inputs, not only `echo` on a laptop.
