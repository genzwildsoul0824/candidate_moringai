"""Feature 5: closing the calls that a crash left unfinished."""
import asyncio
import time

import asyncpg

from gateway.execution import finish
from gateway.logs import log

_INSTANCE_LOCK = 7_240_001  # any fixed number; it names the lock


async def become_only_instance(database_url: str, wait_ms: int) -> asyncpg.Connection:
    """Holds a database lock for as long as this gateway lives.

    Recovery treats every unfinished call as abandoned, which would be wrong while another
    gateway is still working on them. Postgres frees the lock when the process dies.
    """
    conn = await asyncpg.connect(database_url)
    deadline = time.monotonic() + wait_ms / 1000
    while not await conn.fetchval("SELECT pg_try_advisory_lock($1)", _INSTANCE_LOCK):
        if time.monotonic() > deadline:
            await conn.close()
            raise RuntimeError("another gateway is already using this database")
        await asyncio.sleep(0.1)
    return conn


async def recover_calls(state) -> None:
    """Runs before any request is accepted. Never calls a tool again.

    running: an attempt was in flight, so the tool may have acted -> outcome unknown.
    pending: nothing in flight, so keep what earlier attempts already told us.
    """
    unfinished = await state.db.fetch(
        """SELECT id, state, outcome_unknown FROM calls
           WHERE state IN ('pending', 'running') ORDER BY admitted_at""")
    for call in unfinished:
        await finish(state, call["id"], "failed",
                     error={"reason": "gateway_crashed", "tool_status": None},
                     outcome_unknown=call["state"] == "running" or call["outcome_unknown"])
        log.warning("closed a call left by a crash", extra={"fields": {
            "call_id": call["id"], "was": call["state"]}})
