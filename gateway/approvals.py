"""Feature 10: a person must approve each call to a destructive tool.

pending_approval -> pending (approved, then runs as usual) | rejected (refused or expired)
"""
import asyncio
import json
import re
import uuid
from typing import Annotated

import asyncpg
from fastapi import APIRouter, Depends, Header, Request

from gateway import audit
from gateway.auth import AGENT_ID_PATTERN, require_admin
from gateway.concurrency import acquire_slot
from gateway.errors import ApiError, AsciiJSONResponse
from gateway.execution import start_call
from gateway.logs import log
from gateway.policy import check_permission
from gateway.registry import get_tool

router = APIRouter()
SWEEP_SECONDS = 1
ALREADY_DECIDED = "This call is not waiting for approval any more"


async def _audit(conn, state, call: asyncpg.Record, outcome: str, detail: str | None,
                 approver: str | None) -> None:
    await audit.append(
        conn, state.settings.audit_hmac_key, call_id=call["id"], agent_id=call["agent_id"],
        tool=call["tool"], input=call["input"], outcome=outcome, detail=detail,
        approver=approver, filters=call["filter_actions"], started_at=call["admitted_at"])


async def _close(conn, state, call: asyncpg.Record, reason: str, approver: str | None) -> None:
    """Ends a call that will never run. The caller holds the lock on its row."""
    await conn.execute(
        """UPDATE calls SET state = 'rejected', error = $2, pending_input = NULL,
                            finished_at = clock_timestamp() WHERE id = $1""",
        call["id"], {"reason": reason, "tool_status": None})
    await _audit(conn, state, call, "rejected", reason, approver)


async def _lock_waiting(conn, call_id) -> asyncpg.Record | None:
    """Locks the call, so two decisions, or a decision and the expiry, take turns."""
    return await conn.fetchrow(
        """SELECT *, approval_expires_at <= clock_timestamp() AS expired
           FROM calls WHERE id = $1 AND state = 'pending_approval' FOR UPDATE""", call_id)


async def identify_approver(
    call_id: uuid.UUID, request: Request,
    x_admin_token: Annotated[str, Header()] = "",
    x_approver_id: Annotated[str, Header()] = "",
    x_agent_id: Annotated[str, Header()] = "",
) -> str:
    """The agent that made the call is refused first, whatever else it sends."""
    state = request.app.state
    call = await state.db.fetchrow("SELECT * FROM calls WHERE id = $1", call_id)
    names = {x_approver_id.casefold(), x_agent_id.casefold()}
    if call and call["agent_id"].casefold() in names:
        async with state.db.acquire() as conn, conn.transaction():
            await _audit(conn, state, call, "approval_refused", "self_approval", call["agent_id"])
        raise ApiError(403, "self_approval", "An agent cannot decide on its own call")

    await require_admin(request, x_admin_token)
    if not re.fullmatch(AGENT_ID_PATTERN, x_approver_id):
        raise ApiError(400, "approver_id_required", "A valid X-Approver-ID header is required")
    if call is None:
        raise ApiError(404, "call_not_found", "No call has this ID")
    return x_approver_id


Approver = Annotated[str, Depends(identify_approver)]


@router.get("/admin/approvals", dependencies=[Depends(require_admin)])
async def list_waiting(request: Request):
    """Shows the real input: nobody should approve something they cannot see."""
    rows = await request.app.state.db.fetch(
        """SELECT * FROM calls WHERE state = 'pending_approval'
           AND approval_expires_at > clock_timestamp() ORDER BY admitted_at LIMIT 100""")
    return AsciiJSONResponse({"approvals": [{
        "call_id": str(r["id"]), "agent_id": r["agent_id"], "tool": r["tool"],
        "input": json.loads(r["pending_input"]),
        "expires_at": r["approval_expires_at"].isoformat(),
    } for r in rows]})


@router.post("/admin/calls/{call_id}/approve", status_code=202)
async def approve(call_id: uuid.UUID, request: Request, approver: Approver):
    state = request.app.state
    async with state.db.acquire() as conn, conn.transaction():
        call = await _lock_waiting(conn, call_id)
        if call is None:
            raise ApiError(409, "already_decided", ALREADY_DECIDED)
        if not call["expired"]:
            # Things may have changed since the agent asked. If the agent lost its permission,
            # or the tool is full or paused, this raises and the call simply keeps waiting.
            tool = await get_tool(conn, call["tool"])
            await check_permission(conn, call["agent_id"], tool)
            await acquire_slot(conn, call["tool"], call_id)
            approved = await conn.fetchrow(
                """UPDATE calls SET state = 'pending', pending_input = NULL
                   WHERE id = $1 RETURNING *""", call_id)
            await _audit(conn, state, call, "approved", None, approver)
        else:
            await _close(conn, state, call, "approval_expired", None)
    if call["expired"]:
        raise ApiError(409, "approval_expired", "The time to approve this call has passed")

    start_call(state, approved, tool, json.loads(call["pending_input"]))
    return {"call_id": str(call_id), "decision": "approved", "approver": approver}


@router.post("/admin/calls/{call_id}/reject")
async def reject(call_id: uuid.UUID, request: Request, approver: Approver):
    state = request.app.state
    async with state.db.acquire() as conn, conn.transaction():
        call = await _lock_waiting(conn, call_id)
        if call is None:
            raise ApiError(409, "already_decided", ALREADY_DECIDED)
        await _close(conn, state, call, "approval_rejected", approver)
    return {"call_id": str(call_id), "decision": "rejected", "approver": approver}


async def expire_approvals(state) -> None:
    """Runs for as long as the gateway does. Also catches calls that expired while it was down."""
    while True:
        try:
            due = await state.db.fetch(
                """SELECT id FROM calls WHERE state = 'pending_approval'
                   AND approval_expires_at <= clock_timestamp() LIMIT 100""")
            for row in due:
                async with state.db.acquire() as conn, conn.transaction():
                    if call := await _lock_waiting(conn, row["id"]):
                        await _close(conn, state, call, "approval_expired", None)
        except Exception:
            log.exception("could not expire approvals")  # try again on the next round
        await asyncio.sleep(SWEEP_SECONDS)
