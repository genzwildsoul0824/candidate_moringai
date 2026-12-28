"""Feature 12: reading the audit log in pages, fast verification, and automatic checks.

A full check reads every record. If all is well it saves a signed checkpoint: "up to this
record everything was fine". A fast check starts there and reads only what is newer.

A fast check misses a change made before the checkpoint. That is why full checks still run.
"""
import asyncio
import hashlib
import hmac
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import AwareDatetime

from gateway.audit import GENESIS, record_hash, verify_chain
from gateway.auth import require_admin
from gateway.errors import AsciiJSONResponse
from gateway.logs import log

router = APIRouter()
Mode = Literal["full", "fast"]
# A check can take seconds. Without this, many at once would use up the database connections.
_one_at_a_time = asyncio.Lock()


def _sign(key: str, seq: int, last_hash: str) -> str:
    # "checkpoint:" keeps this apart from the head's signature, so one cannot pose as the other.
    text = f"checkpoint:{seq}:{last_hash}"
    return hmac.new(key.encode(), text.encode(), hashlib.sha256).hexdigest()


async def _start_from_checkpoint(conn, key: str) -> tuple[int, str]:
    """Falls back to the start of the log if the checkpoint or its record is not genuine."""
    saved = await conn.fetchrow("SELECT seq, hash, mac FROM audit_checkpoint")
    if saved and hmac.compare_digest(saved["mac"], _sign(key, saved["seq"], saved["hash"])):
        record = await conn.fetchrow("SELECT * FROM audit_log WHERE seq = $1", saved["seq"])
        if record and record["hash"] == saved["hash"] == record_hash(record):
            return saved["seq"], saved["hash"]
    return 0, GENESIS


async def run_check(state, mode: Mode) -> dict:
    key = state.settings.audit_hmac_key
    async with _one_at_a_time, state.db.acquire() as conn:
        # One snapshot for the log and its head, so calls made meanwhile cannot look like damage.
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            start = await _start_from_checkpoint(conn, key) if mode == "fast" else (0, GENESIS)
            report, last_hash = await verify_chain(conn, key, *start)
        if report["status"] == "ok":
            report["checked"] = report["records"] - start[0]
            if report["checked"]:
                await conn.execute(
                    """INSERT INTO audit_checkpoint (seq, hash, mac) VALUES ($1, $2, $3)
                       ON CONFLICT (only_row) DO UPDATE
                       SET seq = excluded.seq, hash = excluded.hash, mac = excluded.mac""",
                    report["records"], last_hash, _sign(key, report["records"], last_hash))
    return {**report, "mode": mode}


@router.get("/audit/verify")
async def verify(request: Request, mode: Mode = "full"):
    return await run_check(request.app.state, mode)


@router.get("/audit/status")
async def status(request: Request):
    """The latest automatic checks."""
    rows = await request.app.state.db.fetch("SELECT * FROM audit_checks")
    return {r["mode"]: {**r["report"], "checked_at": r["checked_at"].isoformat()} for r in rows}


async def check_automatically(state) -> None:
    """Runs for as long as the gateway does. The times are stored, so a restart keeps them."""
    schedule = (("full", state.settings.audit_full_interval_s),
                ("fast", state.settings.audit_fast_interval_s))
    while True:
        try:
            for mode, every in schedule:
                if await state.db.fetchval(
                        """SELECT 1 FROM audit_checks WHERE mode = $1
                           AND checked_at > clock_timestamp() - make_interval(secs => $2)""",
                        mode, every):
                    continue
                report = await run_check(state, mode)
                await state.db.execute(
                    """INSERT INTO audit_checks (mode, checked_at, report)
                       VALUES ($1, clock_timestamp(), $2)
                       ON CONFLICT (mode) DO UPDATE
                       SET checked_at = excluded.checked_at, report = excluded.report""",
                    mode, report)
                if report["status"] != "ok":
                    log.error("audit log is broken", extra={"fields": report})
        except Exception:
            log.exception("automatic audit check failed")  # try again on the next round
        await asyncio.sleep(1)


@router.get("/audit", dependencies=[Depends(require_admin)])
async def list_records(
    request: Request,
    agent_id: str | None = Query(None, pattern=r"^[A-Za-z0-9._:-]{1,128}$"),
    tool: str | None = Query(None, pattern=r"^[a-z0-9_()-]{1,64}$"),
    start: Annotated[AwareDatetime | None, Query(alias="from")] = None,
    end: Annotated[AwareDatetime | None, Query(alias="to")] = None,
    after: int = Query(0, ge=0, le=2**63 - 1),
    limit: int = Query(50, ge=1, le=500),
):
    """Oldest first. The next page starts after the last number seen, not after a row count.

    That is safe while calls are written: a number is given out under the head lock, which is
    held until commit, so a lower number can never appear after a higher one.
    """
    rows = await request.app.state.db.fetch(
        """SELECT * FROM audit_log
           WHERE seq > $1
             AND ($2::text IS NULL OR agent_id = $2)
             AND ($3::text IS NULL OR tool = $3)
             AND ($4::timestamptz IS NULL OR finished_at >= $4)
             AND ($5::timestamptz IS NULL OR finished_at < $5)
           ORDER BY seq LIMIT $6""",
        after, agent_id, tool, start, end, limit + 1)  # one extra shows if there is more
    page = rows[:limit]
    return AsciiJSONResponse({
        "records": [{k: str(v) if k == "call_id" and v else
                     v.isoformat() if k.endswith("_at") else v
                     for k, v in dict(r).items()} for r in page],
        "next_after": page[-1]["seq"] if page else after,
        "has_more": len(rows) > limit,
    })
