"""Feature 7: the cap on calls in flight per tool, and the circuit breaker.

Both live in Postgres. A slot is calls.holds_slot, so the crash recovery that closes a call
also frees its slot. The breaker is three columns on the tool:

closed     breaker_open_until is NULL; breaker_failures counts failed attempts in a row
open       breaker_open_until is in the future: every call is refused
half-open  breaker_open_until has passed: one call, the probe, may test the tool
"""
import math

import asyncpg

from gateway.errors import ApiError
from gateway.logs import log


def _circuit_open(wait_seconds: float) -> ApiError:
    return ApiError(503, "circuit_open", "This tool keeps failing, so calls to it are paused",
                    headers={"Retry-After": str(max(1, math.ceil(wait_seconds)))})


async def acquire_slot(conn: asyncpg.Connection, tool: str, call_id) -> None:
    """Takes a slot for one attempt, or raises a 503. Needs a transaction.

    Locking the tool's row makes "count, then take" one step. As with the rate limit, the
    count is a separate statement, so it sees every slot taken while we waited.
    """
    # NO KEY: a plain FOR UPDATE would also block every insert that refers to this tool.
    state = await conn.fetchrow(
        """SELECT max_concurrency, probe_call_id, breaker_open_until IS NOT NULL AS tripped,
                  extract(epoch FROM breaker_open_until - clock_timestamp()) AS wait
           FROM tools WHERE name = $1 FOR NO KEY UPDATE""", tool)
    if state["tripped"] and (state["wait"] > 0 or state["probe_call_id"]):
        raise _circuit_open(state["wait"])

    in_flight = await conn.fetchval(
        "SELECT count(*) FROM calls WHERE tool = $1 AND holds_slot", tool)
    if in_flight >= state["max_concurrency"]:
        raise ApiError(503, "tool_busy", "This tool is at its limit of calls in flight",
                       headers={"Retry-After": "1"})

    await conn.execute("UPDATE calls SET holds_slot = true WHERE id = $1", call_id)
    if state["tripped"]:
        await conn.execute("UPDATE tools SET probe_call_id = $2 WHERE name = $1", tool, call_id)


async def record_result(conn: asyncpg.Connection, tool: str, call_id, tool_ok: bool | None,
                        settings) -> None:
    """Tells the breaker how an attempt went. None: unknown, for example after a crash.

    While the circuit is open only the probe counts, not older calls that end late.
    """
    if tool_ok is None:
        await conn.execute(
            "UPDATE tools SET probe_call_id = NULL WHERE name = $1 AND probe_call_id = $2",
            tool, call_id)
    elif tool_ok:
        await conn.execute(
            """UPDATE tools SET breaker_failures = 0, breaker_open_until = NULL,
                                probe_call_id = NULL
               WHERE name = $1 AND (probe_call_id = $2
                                    OR (breaker_open_until IS NULL AND breaker_failures > 0))""",
            tool, call_id)
    else:
        opened = await conn.fetchval(
            """UPDATE tools SET
                   breaker_failures = breaker_failures + 1,
                   breaker_open_until = CASE
                       WHEN probe_call_id = $2 OR breaker_failures + 1 >= $3
                       THEN clock_timestamp() + make_interval(secs => $4) END,
                   probe_call_id = NULL
               WHERE name = $1 AND (probe_call_id = $2 OR breaker_open_until IS NULL)
               RETURNING breaker_open_until""",
            tool, call_id, settings.breaker_failures, settings.breaker_cooldown_ms / 1000)
        if opened:
            log.warning("circuit opened", extra={"fields": {"tool": tool, "until": opened}})
