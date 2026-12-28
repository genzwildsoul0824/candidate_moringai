"""Feature 2: which tools an agent may call, and how often."""
import math
from typing import Annotated

import asyncpg
from fastapi import APIRouter, Depends, Path, Request
from pydantic import BaseModel, ConfigDict, StrictBool

from gateway.auth import AGENT_ID_PATTERN, require_admin
from gateway.errors import ApiError
from gateway.registry import ToolName, get_tool

router = APIRouter()
WINDOW_SECONDS = 60


class PermissionRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allowed: StrictBool


@router.put("/admin/agents/{agent_id}/tools/{name}", dependencies=[Depends(require_admin)])
async def put_permission(agent_id: Annotated[str, Path(pattern=f"^{AGENT_ID_PATTERN}$")],
                         name: ToolName, rule: PermissionRule, request: Request):
    db = request.app.state.db
    await get_tool(db, name)
    await db.execute(
        """INSERT INTO permissions (agent_id, tool, allowed) VALUES ($1, $2, $3)
           ON CONFLICT (agent_id, tool) DO UPDATE SET allowed = excluded.allowed""",
        agent_id, name, rule.allowed)
    return {"agent_id": agent_id, "tool": name, "allowed": rule.allowed}


async def check_permission(db, agent_id: str, tool: asyncpg.Record) -> None:
    """The admin's rule for this agent wins. Without one, only default tools are allowed."""
    rule = await db.fetchval(
        "SELECT allowed FROM permissions WHERE agent_id = $1 AND tool = $2",
        agent_id, tool["name"])
    allowed = tool["default_allowed"] if rule is None else rule
    if not allowed:
        raise ApiError(403, "tool_not_allowed", "This agent may not use this tool")


async def lock_rate_limit(conn: asyncpg.Connection, agent_id: str, tool: str) -> None:
    """Makes calls by one agent to one tool take turns until this transaction ends.

    So "count, then insert" is one step. The lock and the count must stay two separate
    statements: the count then sees every call committed while we waited for the lock.
    """
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"rate/{agent_id}/{tool}")


async def check_rate_limit(conn: asyncpg.Connection, agent_id: str, tool: str, limit: int) -> None:
    """Sliding window. Needs lock_rate_limit first, in the transaction that inserts the call."""
    recent = await conn.fetchrow(
        """SELECT count(*) AS calls,
                  extract(epoch FROM clock_timestamp() - min(admitted_at)) AS oldest_age
           FROM calls
           WHERE agent_id = $1 AND tool = $2
             AND admitted_at > clock_timestamp() - make_interval(secs => $3)""",
        agent_id, tool, WINDOW_SECONDS)
    if recent["calls"] >= limit:
        # A place frees up when the oldest call leaves the window.
        wait = max(1, math.ceil(WINDOW_SECONDS - recent["oldest_age"]))
        raise ApiError(429, "rate_limited",
                       f"At most {limit} calls per minute to this tool",
                       headers={"Retry-After": str(wait)})
