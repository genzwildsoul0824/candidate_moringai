"""Running a tool call. For now: one attempt, and the result is not stored (step 5)."""
import asyncio
import uuid

import httpx
from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict

from gateway.auth import AgentId
from gateway.errors import ApiError
from gateway.logs import request_id_var
from gateway.policy import check_permission, check_rate_limit
from gateway.registry import check_input, get_tool

router = APIRouter()


class CallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool: str
    input: dict


async def send_to_tool(client: httpx.AsyncClient, url: str, call_id: str, data: dict,
                       timeout_ms: int):
    """One attempt. The timeout covers the whole exchange, not each read."""
    async with asyncio.timeout(timeout_ms / 1000):
        response = await client.post(url, json=data, headers={
            "Idempotency-Key": call_id,
            "X-Request-ID": request_id_var.get() or "",
        })
    if not response.is_success:
        raise ApiError(502, "tool_failed", f"The tool answered with status {response.status_code}",
                       call_id=call_id)
    try:
        return response.json()
    except ValueError:
        raise ApiError(502, "tool_failed", "The tool did not return valid JSON",
                       call_id=call_id) from None


@router.post("/calls")
async def create_call(body: CallRequest, request: Request, agent_id: AgentId):
    state = request.app.state
    tool = await get_tool(state.db, body.tool)
    await check_permission(state.db, agent_id, tool)
    check_input(tool["input_schema"], body.input)

    call_id = str(uuid.uuid4())
    # Committed before the tool is contacted, so no lock is held while the tool works.
    async with state.db.acquire() as conn, conn.transaction():
        await check_rate_limit(conn, agent_id, tool["name"], state.settings.rate_limit_per_minute)
        await conn.execute(
            """INSERT INTO calls (id, agent_id, tool, admitted_at)
               VALUES ($1, $2, $3, clock_timestamp())""", call_id, agent_id, tool["name"])

    try:
        result = await send_to_tool(state.http, tool["url"], call_id, body.input,
                                    tool["timeout_ms"] or state.settings.tool_timeout_ms)
    except (TimeoutError, httpx.TimeoutException):
        raise ApiError(502, "tool_failed", "The tool did not answer in time",
                       call_id=call_id) from None
    except httpx.HTTPError:
        raise ApiError(502, "tool_failed", "The connection to the tool failed",
                       call_id=call_id) from None
    return {"call_id": call_id, "status": "succeeded", "result": result}
