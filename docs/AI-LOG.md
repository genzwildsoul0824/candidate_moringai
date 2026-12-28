# AI log

Fill this in as you go, not at the end. Short entries are fine.

We're not counting how often you used AI. We want to see that you checked its work.

---

## Entry 1: retrying a payment could send it twice

**What I asked for**

A retry design for tool calls.

**What it got wrong**

The AI proposed retrying every timeout. If a payment tool had already sent the money but replied too slowly, the retry would send it again.

**How I caught it**

I questioned the design before any code was written, using an example: "send $10 to Bob", timeout, retry, and Bob gets $20.

**What I changed**

Every tool must now declare `retry_safe`. If it is false, a timeout, dropped connection or 5xx is not retried, and the call is reported as `outcome_unknown`.

---

## Entry 2: tests passed, but on old code

**What I asked for**

The tool registry, with tests.

**What it got wrong**

The AI rebuilt the images with `docker compose build`, which skips the `tests` service because it is in a separate profile. The tests ran on the previous step's code and passed.

**How it was caught**

The AI noticed the run reported 7 tests, the old number, although new ones had been added.

**What changed**

Tests are always run with `docker compose run --rm --build tests`, and we check the test count, not only "passed".

---

## Entry 3: every failed call returned a 500

**What I asked for**

Retries, with a clear error once every attempt has failed.

**What it got wrong**

The error response crashed. The call's own `status` field clashed with a function argument also named `status`, so agents got a 500 instead of the 502 with details.

**How it was caught**

The new tests: 11 of them failed, all on failed calls. Successful calls worked, so a quick manual try would have missed it.

**What changed**

The function's own arguments are now positional-only, so the names can no longer clash.

---

## Decisions I made myself

- **Critical actions need different handling from safe ones.** I raised this with the payment example, and it led to `retry_safe`.
- **Check a tool's status before retrying.** This was my idea. We postponed it as an optional `status_url` so the core features come first.
- **New agents get a set of basic tools.** The AI suggested blocking everything by default. I wanted basic tools such as search to work straight away, so the admin can now mark a tool as a default.

The AI proposed these, and I agreed after discussing each one: admin-only tool registration, a required idempotency key, no re-run after a crash, a sliding window for the rate limit, a 409 for the same key with different input, and an immediate 503 when a tool is full.
