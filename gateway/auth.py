"""Who is calling. Agents are identified, not authenticated: the brief allows a plain header."""
import re
import secrets
from typing import Annotated

from fastapi import Depends, Header, Request

from gateway.errors import ApiError

AGENT_ID_PATTERN = r"[A-Za-z0-9._:-]{1,128}"


async def require_admin(request: Request, x_admin_token: Annotated[str, Header()] = "") -> None:
    expected = request.app.state.settings.admin_token
    # compare_digest takes the same time wherever the strings differ.
    if not secrets.compare_digest(x_admin_token.encode(), expected.encode()):
        raise ApiError(401, "admin_token_required", "A valid X-Admin-Token header is required")


async def require_agent(x_agent_id: Annotated[str, Header()] = "") -> str:
    if not re.fullmatch(AGENT_ID_PATTERN, x_agent_id):
        raise ApiError(401, "agent_id_required", "A valid X-Agent-ID header is required")
    return x_agent_id


AgentId = Annotated[str, Depends(require_agent)]
