"""Feature 4: running an admitted call, with a timeout, retries and backoff.

pending  = admitted, no attempt in flight (before the first attempt, or during backoff)
running  = an attempt may have reached the tool
succeeded | failed = final
"""
import asyncio
import json
import random
import time
from dataclasses import dataclass
from typing import Any

import asyncpg
import httpx

from gateway import audit
from gateway.logs import log, request_id_var

MAX_BACKOFF_SECONDS = 10


@dataclass
class Attempt:
    ok: bool = False
    result: Any = None
    reason: str | None = None
    tool_status: int | None = None
    sent: bool = True          # False: the request certainly never reached the tool
    may_have_run: bool = False  # the tool may have done the work although we saw a failure
    transient: bool = False    # trying again could help


def _refuse_constant(name: str):
    raise ValueError(f"{name} is not valid JSON")


def dump_json(value) -> str:
    """Strict, ASCII-only JSON: safe to store and send whatever characters it holds."""
    return json.dumps(value, allow_nan=False, separators=(",", ":"))


async def attempt_call(client: httpx.AsyncClient, url: str, call_id: str, data: dict,
                       timeout_ms: int) -> Attempt:
    try:
        # Covers the whole exchange, so a tool that sends its answer slowly is cut off too.
        async with asyncio.timeout(timeout_ms / 1000):
            response = await client.post(url, content=dump_json(data), headers={
                "Content-Type": "application/json",
                "Idempotency-Key": call_id,
                "X-Request-ID": request_id_var.get() or "",
            })
    except TimeoutError:
        return Attempt(reason="timeout", may_have_run=True, transient=True)
    except httpx.ConnectError:
        return Attempt(reason="connection_failed", sent=False, transient=True)
    except httpx.HTTPError:
        return Attempt(reason="connection_dropped", may_have_run=True, transient=True)

    status = response.status_code
    if status >= 500:
        return Attempt(reason="tool_error", tool_status=status, may_have_run=True, transient=True)
    if not response.is_success:
        return Attempt(reason="tool_rejected", tool_status=status)
    try:
        return Attempt(ok=True, result=json.loads(response.content,
                                                  parse_constant=_refuse_constant))
    except ValueError:
        return Attempt(reason="bad_response", tool_status=status, may_have_run=True)


def backoff_seconds(failed_attempts: int, base_ms: int) -> float:
    """Doubles each time. Up to 50% jitter spreads retries out, and each wait still grows."""
    wait = base_ms / 1000 * 2 ** (failed_attempts - 1)
    return min(wait, MAX_BACKOFF_SECONDS) * random.uniform(1, 1.5)


async def finish(state, call_id, outcome: str, result=None, error=None,
                 outcome_unknown=False) -> asyncpg.Record:
    """Saves the final state and its audit record together: both are kept, or neither."""
    async with state.db.acquire() as conn, conn.transaction():
        call = await conn.fetchrow(
            """UPDATE calls SET state = $2, result = $3, error = $4, outcome_unknown = $5,
                                finished_at = clock_timestamp()
               WHERE id = $1 AND state IN ('pending', 'running') RETURNING *""",
            call_id, outcome, result, error, outcome_unknown)
        if call is None:  # already final: never change it, never audit it twice
            return await conn.fetchrow("SELECT * FROM calls WHERE id = $1", call_id)
        await audit.append(
            conn, state.settings.audit_hmac_key, call_id=call["id"], agent_id=call["agent_id"],
            tool=call["tool"], input=call["input"], outcome=outcome,
            detail=error["reason"] if error else None,
            output=audit.masked_json(result) if outcome == "succeeded" else None,
            attempts=call["attempts"], started_at=call["admitted_at"])
        return call


async def run_call(state, call_id: str, tool: asyncpg.Record, data: dict) -> asyncpg.Record:
    """Always leaves the call in a final state, unless the gateway or database goes down."""
    try:
        return await _run_attempts(state, call_id, tool, data)
    except Exception:
        log.exception("call failed unexpectedly", extra={"fields": {"call_id": call_id}})
        return await finish(state, call_id, "failed",
                            error={"reason": "internal_error", "tool_status": None},
                            outcome_unknown=True)


async def _run_attempts(state, call_id: str, tool: asyncpg.Record, data: dict) -> asyncpg.Record:
    settings, db = state.settings, state.db
    timeout_ms = tool["timeout_ms"] or settings.tool_timeout_ms
    outcome_unknown = False

    for number in range(1, settings.max_attempts + 1):
        # Saved before the tool is contacted, so a crash never hides a possible run.
        await db.execute("UPDATE calls SET state = 'running', attempts = $2 WHERE id = $1",
                         call_id, number)
        started = time.perf_counter()
        attempt = await attempt_call(state.http, tool["url"], call_id, data, timeout_ms)
        log.info("tool attempt", extra={"fields": {
            "call_id": call_id, "tool": tool["name"], "attempt": number,
            "outcome": "ok" if attempt.ok else attempt.reason,
            "tool_status": attempt.tool_status,
            "tool_ms": round((time.perf_counter() - started) * 1000, 1),
        }})
        if attempt.ok:
            return await finish(state, call_id, "succeeded", result=attempt.result)

        outcome_unknown = outcome_unknown or attempt.may_have_run
        # A request that never left is always safe to repeat. Otherwise the tool decides.
        may_retry = attempt.transient and (not attempt.sent or tool["retry_safe"])
        if not may_retry or number == settings.max_attempts:
            break
        await db.execute("UPDATE calls SET state = 'pending', outcome_unknown = $2 WHERE id = $1",
                         call_id, outcome_unknown)
        await asyncio.sleep(backoff_seconds(number, settings.retry_base_ms))

    return await finish(
        state, call_id, "failed", outcome_unknown=outcome_unknown,
        error={"reason": attempt.reason, "tool_status": attempt.tool_status})
