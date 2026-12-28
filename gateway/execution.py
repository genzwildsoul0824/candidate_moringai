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
from gateway.concurrency import acquire_slot, record_result
from gateway.credentials import Credential, CredentialUnavailable, load_credential
from gateway.errors import ApiError
from gateway.filters import Blocked, apply_filters
from gateway.limits import too_deep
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
    blocked: dict | None = None  # set when the answer broke the output size limit
    transient: bool = False    # trying again could help


def _refuse_constant(name: str):
    raise ValueError(f"{name} is not valid JSON")


def dump_json(value) -> str:
    """Strict, ASCII-only JSON: safe to store and send whatever characters it holds."""
    return json.dumps(value, allow_nan=False, separators=(",", ":"))


async def attempt_call(client: httpx.AsyncClient, url: str, call_id: str, data: dict,
                       timeout_ms: int, settings, credential: Credential | None) -> Attempt:
    content = bytearray()
    try:
        # Covers the whole exchange, so a tool that sends its answer slowly is cut off too.
        async with asyncio.timeout(timeout_ms / 1000):
            async with client.stream("POST", url, content=dump_json(data), headers={
                **(credential.as_headers() if credential else {}),
                "Content-Type": "application/json",
                "Accept-Encoding": "identity",
                "Idempotency-Key": call_id,
                "X-Request-ID": request_id_var.get() or "",
            }) as response:
                status = response.status_code
                if status >= 500:
                    return Attempt(reason="tool_error", tool_status=status,
                                   may_have_run=True, transient=True)
                if not response.is_success:
                    return Attempt(reason="tool_rejected", tool_status=status)
                # Raw bytes: never unpack, so a small compressed answer cannot fill memory.
                async for chunk in response.aiter_raw():
                    content += chunk
                    if len(content) > settings.max_output_bytes:
                        return _too_big(status, f"larger than {settings.max_output_bytes} bytes")
    except TimeoutError:
        return Attempt(reason="timeout", may_have_run=True, transient=True)
    except httpx.ConnectError:
        return Attempt(reason="connection_failed", sent=False, transient=True)
    except httpx.HTTPError:
        return Attempt(reason="connection_dropped", may_have_run=True, transient=True)

    if too_deep(bytes(content), settings.max_json_depth):
        return _too_big(status, f"nested deeper than {settings.max_json_depth} levels")
    try:
        return Attempt(ok=True, tool_status=status,
                       result=json.loads(content, parse_constant=_refuse_constant))
    except ValueError:
        return Attempt(reason="bad_response", tool_status=status, may_have_run=True)


def _too_big(status: int, problem: str) -> Attempt:
    return Attempt(reason="output_blocked", tool_status=status, blocked={
        "filter": "output_size", "action": "block", "reason": f"the output is {problem}"})


def backoff_seconds(failed_attempts: int, base_ms: int) -> float:
    """Doubles each time. Up to 50% jitter spreads retries out, and each wait still grows."""
    wait = base_ms / 1000 * 2 ** (failed_attempts - 1)
    return min(wait, MAX_BACKOFF_SECONDS) * random.uniform(1, 1.5)


async def finish(state, call_id, outcome: str, result=None, error=None,
                 outcome_unknown=False, filter_actions=None,
                 tool_ok: bool | None = None) -> asyncpg.Record:
    """Saves the final state, frees the slot and writes the audit record: all, or nothing.

    tool_ok tells the circuit breaker whether the tool is working. None: we cannot say.
    """
    async with state.db.acquire() as conn, conn.transaction():
        call = await conn.fetchrow(
            """UPDATE calls SET state = $2, result = $3, error = $4, outcome_unknown = $5,
                                filter_actions = coalesce($6, filter_actions),
                                holds_slot = false,
                                finished_at = clock_timestamp()
               WHERE id = $1 AND state IN ('pending', 'running') RETURNING *""",
            call_id, outcome, result, error, outcome_unknown, filter_actions)
        if call is None:  # already final: never change it, never audit it twice
            return await conn.fetchrow("SELECT * FROM calls WHERE id = $1", call_id)
        await record_result(conn, call["tool"], call["id"], tool_ok, state.settings)
        await audit.append(
            conn, state.settings.audit_hmac_key, call_id=call["id"], agent_id=call["agent_id"],
            tool=call["tool"], input=call["input"], outcome=outcome,
            detail=error["reason"] if error else None,
            output=audit.masked_json(result) if outcome == "succeeded" else None,
            filters=call["filter_actions"], attempts=call["attempts"], started_at=call["admitted_at"])
        return call


def start_call(state, call: asyncpg.Record, tool: asyncpg.Record, data: dict) -> asyncio.Task:
    """Runs an admitted call in its own task, so it finishes even if the request goes away."""
    task = asyncio.create_task(run_call(state, call, tool, data))
    state.running.add(task)  # Python may drop a task that nothing refers to
    task.add_done_callback(state.running.discard)
    return task


async def run_call(state, call: asyncpg.Record, tool: asyncpg.Record,
                   data: dict) -> asyncpg.Record:
    """Always leaves the call in a final state, unless the gateway or database goes down."""
    call_id = str(call["id"])
    try:
        return await _run_attempts(state, call_id, tool, data, call["filter_actions"])
    except Exception:
        log.exception("call failed unexpectedly", extra={"fields": {"call_id": call_id}})
        return await finish(state, call_id, "failed",
                            error={"reason": "internal_error", "tool_status": None},
                            outcome_unknown=True)


async def _run_attempts(state, call_id: str, tool: asyncpg.Record, data: dict,
                        actions: list) -> asyncpg.Record:
    settings, db = state.settings, state.db
    timeout_ms = tool["timeout_ms"] or settings.tool_timeout_ms
    outcome_unknown = False
    sent = 0  # attempts that really went to the tool
    error = None
    try:
        # Read once, so a key replaced meanwhile does not change this call's retries.
        credential = await load_credential(state, tool)
    except CredentialUnavailable:
        log.error("credential cannot be decrypted", extra={"fields": {"tool": tool["name"]}})
        return await finish(state, call_id, "failed", error={
            "reason": "credential_unavailable", "tool_status": None})

    for number in range(1, settings.max_attempts + 1):
        if number > 1:
            await asyncio.sleep(backoff_seconds(number - 1, settings.retry_base_ms))
            try:
                async with db.acquire() as conn, conn.transaction():
                    await acquire_slot(conn, tool["name"], call_id)
            except ApiError as refused:
                error = {"reason": refused.code, "tool_status": None}
                if refused.code == "circuit_open":
                    break
                continue  # the tool is full: this try is used up
        sent += 1
        # Saved before the tool is contacted, so a crash never hides a possible run.
        await db.execute("UPDATE calls SET state = 'running', attempts = $2 WHERE id = $1",
                         call_id, sent)
        started = time.perf_counter()
        attempt = await attempt_call(state.http, tool["url"], call_id, data, timeout_ms,
                                     settings, credential)
        log.info("tool attempt", extra={"fields": {
            "call_id": call_id, "tool": tool["name"], "attempt": sent,
            "outcome": "ok" if attempt.ok else attempt.reason,
            "tool_status": attempt.tool_status,
            "tool_ms": round((time.perf_counter() - started) * 1000, 1),
        }})
        if attempt.ok:
            if credential:  # before anything reads, stores or returns the answer
                cleaned = credential.remove_from(attempt.result)
                if cleaned != attempt.result:
                    attempt.result = cleaned
                    actions = [*actions, {"filter": "credential_guard", "action": "mask",
                                          "reason": "the tool returned its own credential"}]
            try:
                result, more = await apply_filters("output", attempt.result, tool)
            except Blocked as blocked:
                return await _block_output(state, call_id, attempt, actions + blocked.actions)
            return await finish(state, call_id, "succeeded", result=result,
                                filter_actions=actions + more, tool_ok=True)
        if attempt.blocked:
            return await _block_output(state, call_id, attempt, actions + [attempt.blocked])

        outcome_unknown = outcome_unknown or attempt.may_have_run
        error = {"reason": attempt.reason, "tool_status": attempt.tool_status}
        # A request that never left is always safe to repeat. Otherwise the tool decides.
        may_retry = attempt.transient and (not attempt.sent or tool["retry_safe"])
        if not may_retry or number == settings.max_attempts:
            # A 4xx or an unreadable answer still shows that the tool is up.
            return await finish(state, call_id, "failed", error=error,
                                outcome_unknown=outcome_unknown, tool_ok=not attempt.transient)
        # Give up the slot during backoff, so waiting calls do not fill the tool's cap.
        async with db.acquire() as conn, conn.transaction():
            await conn.execute(
                """UPDATE calls SET state = 'pending', holds_slot = false, outcome_unknown = $2
                   WHERE id = $1""", call_id, outcome_unknown)
            await record_result(conn, tool["name"], call_id, False, settings)

    # Ended while waiting to retry: the circuit is open, or the tool stayed full.
    return await finish(state, call_id, "failed", error=error, outcome_unknown=outcome_unknown)


async def _block_output(state, call_id: str, attempt: Attempt, actions: list) -> asyncpg.Record:
    """The tool did its work, so this is final: no retry, and the outcome is not unknown."""
    return await finish(
        state, call_id, "failed", filter_actions=actions, tool_ok=True,
        error={"reason": "output_blocked", "tool_status": attempt.tool_status})
