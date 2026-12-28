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

## Entry 4: ten bad URLs could hold a call for 20 seconds

**What I asked for**

A filter that blocks internal URLs.

**What it got wrong**

It looked up each host name one after another, with up to 2 seconds for each. One call with 10 bad URLs could wait 20 seconds.

**How it was caught**

A speed test with hostile text took 4 seconds. Measuring showed it was waiting for DNS, not working, which led to the one-by-one lookups.

**What changed**

All URLs in a call are checked at the same time, and a new test covers it.

---

## Entry 5: a wrong guess about what is slow

**What I asked for**

A performance test, and what slows down first.

**What it got wrong**

Before measuring, the AI wrote in the README that the audit log lock would slow down first.

**How it was caught**

The performance test measured it: the gateway's CPU was the limit, at 98% with 400 calls a second. Waiting for locks only showed up at that rate.

**What changed**

The README and the design note now give the measured answer instead of the guess.

---

## Entry 6: three bugs that all the tests had missed

**What I asked for**

A review of the whole project at the end, when all 273 tests passed.

**What it got wrong**

1. A repeated key could get a 422 instead of its original result, if the tool's schema or filters had changed in between.
2. If someone deleted the signed end of the audit log, every call returned a 500 although the tool had run, and the gateway could not start again.
3. Many slow audit checks at once used up all database connections, so even `/health` had to wait.

**How it was caught**

The AI read all its code again, and confirmed each bug with a temporary test before changing anything.

**What changed**

All three are fixed, and each has a permanent test. Passing tests only prove the cases we thought of.

---

## Decisions I made myself

- **Critical actions need different handling from safe ones.** I raised this with the payment example, and it led to `retry_safe`.
- **Check a tool's status before retrying.** This was my idea. We postponed it as an optional `status_url` so the core features come first.
- **New agents get a set of basic tools.** The AI suggested blocking everything by default. I wanted basic tools such as search to work straight away, so the admin can now mark a tool as a default.
- **Block "ignore previous instructions" in tool output.** The AI wanted to return it with a warning. I disagreed, because it is a harmful prompt on purpose. It is now blocked by default.
- **A simple filter now, a strong one in production.** I asked about dedicated detection libraries. We chose our own patterns for this session and noted what they miss.
- **A separate token for each approver.** The AI's first version let everyone approve with one shared admin token and a typed name, and it advised leaving that for production. I asked to fix it now, so the audit log shows who really approved.
- **Check the audit log automatically.** The AI only described this as something for production. I asked to build it: a fast check every minute and a full one every day.

The AI proposed these, and I agreed after discussing each one: admin-only tool registration, a required idempotency key, no re-run after a crash, a sliding window for the rate limit, a 409 for the same key with different input, an immediate 503 when a tool is full, the design of tool credentials, and the signed checkpoint for fast audit checks.
