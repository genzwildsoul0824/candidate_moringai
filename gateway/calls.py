"""The path every call takes, and feature 3: idempotency."""
import asyncio
import hashlib
import json
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Annotated

import asyncpg
from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel, ConfigDict, Field

from gateway import audit
from gateway.auth import AgentId
from gateway.concurrency import acquire_slot
from gateway.errors import ApiError, AsciiJSONResponse, error_response
from gateway.execution import dump_json, start_call
from gateway.filters import Blocked, apply_filters
from gateway.policy import check_permission, check_rate_limit, lock_rate_limit
from gateway.registry import TOOL_NAME_PATTERN, check_input, get_tool

router = APIRouter()
FINAL_STATES = ("succeeded", "failed", "rejected")
POLL_SECONDS = 0.05


class CallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool: str = Field(pattern=TOOL_NAME_PATTERN)
    input: dict


async def require_idempotency_key(idempotency_key: Annotated[str, Header()] = "") -> str:
    if not re.fullmatch(r"[\x21-\x7e]{1,200}", idempotency_key):
        raise ApiError(400, "idempotency_key_required",
                       "An Idempotency-Key header of 1-200 visible ASCII characters is required")
    return idempotency_key


IdempotencyKey = Annotated[str, Depends(require_idempotency_key)]


def fingerprint(tool: str, data: dict) -> str:
    """The same tool and input always give the same value, whatever the order of JSON fields."""
    try:
        text = json.dumps([tool, data], sort_keys=True, allow_nan=False)
    except ValueError:
        raise ApiError(400, "invalid_request", "NaN and Infinity are not valid JSON") from None
    return hashlib.sha256(text.encode()).hexdigest()


async def find_by_key(conn, agent_id: str, key: str) -> asyncpg.Record | None:
    return await conn.fetchrow(
        "SELECT * FROM calls WHERE agent_id = $1 AND idempotency_key = $2", agent_id, key)


async def admit(db, agent_id: str, key: str, tool: str, input_hash: str, masked_input: str,
                actions: list, limit: int, approval_input: str | None = None,
                approval_ttl_ms: int = 0) -> tuple[asyncpg.Record, bool]:
    """Returns (call, is_new). Only the request that gets is_new=True may run the tool.

    With approval_input, the call waits for a person instead of taking a slot.
    A 429 or 503 rolls everything back, so the agent can use the same key again later.
    """
    async with db.acquire() as conn, conn.transaction():
        await lock_rate_limit(conn, agent_id, tool)
        # A twin request may have been admitted since check_and_admit looked for the key.
        if existing := await find_by_key(conn, agent_id, key):
            return existing, False
        await check_rate_limit(conn, agent_id, tool, limit)
        call = await conn.fetchrow(
            """INSERT INTO calls (id, agent_id, idempotency_key, input_hash, input, tool,
                                  filter_actions, admitted_at, state, pending_input,
                                  approval_expires_at)
               VALUES ($1, $2, $3, $4, $5, $6, $7, clock_timestamp(), $8, $9,
                       clock_timestamp() + make_interval(secs => $10))
               ON CONFLICT (agent_id, idempotency_key) DO NOTHING RETURNING *""",
            uuid.uuid4(), agent_id, key, input_hash, masked_input, tool, actions,
            "pending_approval" if approval_input else "pending", approval_input,
            approval_ttl_ms / 1000 if approval_input else None)
        if call is None:
            # Same key sent for two tools at once: they use different locks, but the
            # unique constraint still lets only one in.
            return await find_by_key(conn, agent_id, key), False
        if not approval_input:
            await acquire_slot(conn, tool, call["id"])
        return call, True


async def wait_until_final(db, call: asyncpg.Record, timeout_ms: int) -> asyncpg.Record:
    """Polls the database rather than memory, so it does not matter who runs the call.

    A call that waits for a person is returned at once: that can take minutes.
    """
    deadline = time.monotonic() + timeout_ms / 1000
    while call["state"] not in (*FINAL_STATES, "pending_approval") and time.monotonic() < deadline:
        await asyncio.sleep(POLL_SECONDS)
        call = await db.fetchrow("SELECT * FROM calls WHERE id = $1", call["id"])
    return call


def view(call: asyncpg.Record) -> dict:
    waiting = call["state"] == "pending_approval"
    return {
        "call_id": str(call["id"]),
        "tool": call["tool"],
        "status": call["state"],
        "attempts": call["attempts"],
        "outcome_unknown": call["outcome_unknown"],
        "result": call["result"],
        "error": call["error"],
        "filter_actions": call["filter_actions"],
        **({"approval_expires_at": call["approval_expires_at"].isoformat()} if waiting else {}),
    }


def to_response(call: asyncpg.Record, replayed: bool):
    headers = {"Idempotent-Replayed": "true"} if replayed else None
    body = view(call)
    if call["state"] == "succeeded":
        return AsciiJSONResponse(body, headers=headers)
    if call["state"] == "rejected":
        details = body.pop("error")
        del body["result"]
        message = ("Nobody approved this call in time"
                   if details["reason"] == "approval_expired" else "A person rejected this call")
        return error_response(403, details["reason"], f"{message}, so the tool did not run",
                              None, headers, **body)
    if call["state"] == "failed":
        code = "tool_failed"
        message = ("The tool may or may not have done the work: check before trying again"
                   if call["outcome_unknown"] else "The tool call failed")
        details = body.pop("error")
        if details["reason"] == "output_blocked":
            code = "output_blocked"
            message = "The tool ran, but its output was blocked: do not simply send the call again"
        del body["result"]
        return error_response(502, code, message, details, headers, **body)
    return AsciiJSONResponse(body, status_code=202, headers=headers)


def _same_call(call: asyncpg.Record, input_hash: str) -> asyncpg.Record:
    if call["input_hash"] != input_hash:
        raise ApiError(409, "idempotency_key_reused",
                       "This Idempotency-Key was already used with a different tool or input")
    return call


async def check_and_admit(state, body: CallRequest, agent_id: str, key: str, input_hash: str,
                          masked_input: str):
    """Every check before the tool, in order. Raises ApiError to reject the call."""
    tool = await get_tool(state.db, body.tool)
    await check_permission(state.db, agent_id, tool)
    # Before the input checks: a repeat gets its original result even if the tool's schema or
    # filters have changed since. It also skips the locks and the rate limit.
    if existing := await find_by_key(state.db, agent_id, key):
        return tool, _same_call(existing, input_hash), False
    check_input(tool["input_schema"], body.input)
    try:
        _, actions = await apply_filters("input", body.input, tool)
    except Blocked as blocked:
        rejection = ApiError(422, "blocked_by_filter", "A safety filter blocked the input",
                             [{"filter": a["filter"], "reason": a["reason"]}
                              for a in blocked.actions if a["action"] == "block"])
        rejection.filter_actions = blocked.actions
        raise rejection from None
    call, is_new = await admit(state.db, agent_id, key, body.tool, input_hash, masked_input, actions,
                               state.settings.rate_limit_per_minute,
                               dump_json(body.input) if tool["risk_level"] == "destructive"
                               else None, state.settings.approval_ttl_ms)
    return tool, _same_call(call, input_hash), is_new


@router.post("/calls")
async def create_call(body: CallRequest, request: Request, agent_id: AgentId,
                      key: IdempotencyKey):
    state = request.app.state
    started_at = datetime.now(timezone.utc)
    input_hash = fingerprint(body.tool, body.input)
    masked_input = audit.masked_json(body.input)
    try:
        tool, call, is_new = await check_and_admit(
            state, body, agent_id, key, input_hash, masked_input)
    except ApiError as rejection:
        async with state.db.acquire() as conn, conn.transaction():
            await audit.append(
                conn, state.settings.audit_hmac_key, agent_id=agent_id, tool=body.tool,
                input=masked_input, outcome="rejected", detail=rejection.code,
                filters=rejection.filter_actions, started_at=started_at)
        raise

    if not is_new:
        call = await wait_until_final(state.db, call, state.settings.duplicate_wait_ms)
        return to_response(call, replayed=True)

    if call["state"] == "pending_approval":
        return to_response(call, replayed=False)
    # Shielded: if this request is cancelled, the call still finishes.
    return to_response(await asyncio.shield(start_call(state, call, tool, body.input)),
                       replayed=False)


@router.get("/calls/{call_id}")
async def get_call(call_id: uuid.UUID, request: Request, agent_id: AgentId):
    """Other agents' calls look the same as calls that do not exist."""
    call = await request.app.state.db.fetchrow(
        "SELECT * FROM calls WHERE id = $1 AND agent_id = $2", call_id, agent_id)
    if call is None:
        raise ApiError(404, "call_not_found", "This agent has no call with this ID")
    return AsciiJSONResponse(view(call))
