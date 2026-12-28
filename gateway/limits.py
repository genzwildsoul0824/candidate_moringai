"""Size and nesting limits. They run on raw bytes, before anything is parsed."""
import re
from datetime import datetime, timezone

from gateway import audit
from gateway.auth import AGENT_ID_PATTERN
from gateway.errors import error_response

# Whole strings are matched first, so brackets inside them are not counted. An unfinished
# string runs to the end, which keeps this linear on hostile input.
_TOKENS = re.compile(rb'"(?:[^"\\]|\\(?:.|\Z))*(?:"|\Z)|[\[{]|[\]}]', re.S)


def too_deep(body: bytes, limit: int) -> bool:
    depth = 0
    for token in _TOKENS.finditer(body):
        first = body[token.start()]
        if first in b"[{":
            depth += 1
            if depth > limit:
                return True
        elif first in b"]}":
            depth -= 1
    return False


class BodyLimitMiddleware:
    def __init__(self, app, max_bytes: int, max_depth: int):
        self.app, self.max_bytes, self.max_depth = app, max_bytes, max_depth

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD"):
            return await self.app(scope, receive, send)

        too_big = f"larger than {self.max_bytes} bytes"
        declared = dict(scope["headers"]).get(b"content-length", b"0")
        if not declared.isdigit() or int(declared) > self.max_bytes:
            return await self._reject(scope, receive, send, too_big)

        # Content-Length can be missing, so count what really arrives too.
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body += message.get("body", b"")
            if len(body) > self.max_bytes:
                return await self._reject(scope, receive, send, too_big)
            if not message.get("more_body", False):
                break
        if too_deep(bytes(body), self.max_depth):
            return await self._reject(scope, receive, send,
                                      f"nested deeper than {self.max_depth} levels")

        replayed = False

        async def replay():
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)

    async def _reject(self, scope, receive, send, problem: str):
        reason = f"the body is {problem}"
        agent = dict(scope["headers"]).get(b"x-agent-id", b"").decode("latin-1")
        if scope["path"] == "/calls" and re.fullmatch(AGENT_ID_PATTERN, agent):
            # The body was never parsed, so the tool is unknown.
            state = scope["app"].state
            async with state.db.acquire() as conn, conn.transaction():
                await audit.append(
                    conn, state.settings.audit_hmac_key, agent_id=agent, tool="(unknown)",
                    input="null", outcome="rejected", detail="body_too_large",
                    filters=[{"filter": "size_limit", "action": "block", "reason": reason}],
                    started_at=datetime.now(timezone.utc))
        response = error_response(413, "body_too_large", reason.capitalize())
        await response(scope, receive, send)
