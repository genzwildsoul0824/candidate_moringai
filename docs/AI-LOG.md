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

## Decisions I made myself

- **Critical actions need different handling from safe ones.** I raised this with the payment example, and it led to `retry_safe`.
- **Check a tool's status before retrying.** This was my idea. We postponed it as an optional `status_url` so the core features come first.

The AI proposed these, and I agreed after discussing each one: no re-run after a crash, a sliding window for the rate limit, a 409 for the same key with different input, and an immediate 503 when a tool is full.
