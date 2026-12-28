"""Feature 11: API keys for tools, which agents must never see.

A key is stored encrypted, decrypted only when a call starts, and removed from the tool's
answer in case the tool sends it back. Replacing a key adds a new version: calls already
running keep the one they started with.

Misses: a tool that returns the key in a changed form, such as reversed or encoded.
"""
from dataclasses import dataclass
from typing import Annotated

import asyncpg
from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from gateway.auth import require_admin
from gateway.registry import ToolName, get_tool

router = APIRouter()
PLACEHOLDER = "[credential]"
# The gateway sets these itself.
RESERVED_HEADERS = {"host", "content-length", "content-type", "transfer-encoding", "connection",
                    "accept-encoding", "idempotency-key", "x-request-id"}


class CredentialUnavailable(Exception):
    """The key exists but cannot be read. The tool must not be called without it."""


@dataclass(frozen=True)
class Credential:
    header: str
    secret: str

    def __repr__(self) -> str:  # so it cannot slip into a log line
        return "Credential(hidden)"

    def as_headers(self) -> dict:
        prefix = "Bearer " if self.header.lower() == "authorization" else ""
        return {self.header: prefix + self.secret}

    def remove_from(self, value):
        """Replaces the key anywhere in the tool's answer, including in field names."""
        if isinstance(value, str):
            return value.replace(self.secret, PLACEHOLDER)
        if isinstance(value, list):
            return [self.remove_from(v) for v in value]
        if isinstance(value, dict):
            return {self.remove_from(k): self.remove_from(v) for k, v in value.items()}
        if self.secret in str(value):  # a key made of digits, returned as a number
            return PLACEHOLDER
        return value


class CredentialSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # At least 8 characters, so removing it from an answer cannot hit ordinary words.
    secret: Annotated[SecretStr, Field(min_length=8, max_length=4096)]
    header: str = Field(default="Authorization", pattern=r"^[A-Za-z0-9-]{1,64}$")

    @field_validator("secret")
    @classmethod
    def _check_secret(cls, secret: SecretStr) -> SecretStr:
        if not all("!" <= c <= "~" for c in secret.get_secret_value()):
            raise ValueError("must be visible ASCII characters without spaces")
        return secret

    @field_validator("header")
    @classmethod
    def _check_header(cls, header: str) -> str:
        if header.lower() in RESERVED_HEADERS:
            raise ValueError("this header is set by the gateway")
        return header


async def load_credential(state, tool: asyncpg.Record) -> Credential | None:
    if tool["credential_id"] is None:
        return None
    row = await state.db.fetchrow(
        "SELECT header, secret_encrypted FROM tool_credentials WHERE id = $1",
        tool["credential_id"])
    try:
        return Credential(row["header"], state.cipher.decrypt(row["secret_encrypted"]).decode())
    except InvalidToken:
        raise CredentialUnavailable from None


@router.put("/admin/tools/{name}/credential", dependencies=[Depends(require_admin)])
async def put_credential(name: ToolName, spec: CredentialSpec, request: Request):
    """The new version and the switch to it are one transaction: there is never a gap."""
    state = request.app.state
    encrypted = state.cipher.encrypt(spec.secret.get_secret_value().encode())
    async with state.db.acquire() as conn, conn.transaction():
        await get_tool(conn, name)
        version = await conn.fetchval(
            """INSERT INTO tool_credentials (tool, header, secret_encrypted)
               VALUES ($1, $2, $3) RETURNING id""", name, spec.header, encrypted)
        await conn.execute("UPDATE tools SET credential_id = $2 WHERE name = $1", name, version)
    return {"tool": name, "header": spec.header, "version": version}


@router.delete("/admin/tools/{name}/credential", dependencies=[Depends(require_admin)])
async def delete_credential(name: ToolName, request: Request):
    """New calls are sent without a key."""
    await get_tool(request.app.state.db, name)
    await request.app.state.db.execute(
        "UPDATE tools SET credential_id = NULL WHERE name = $1", name)
    return {"tool": name, "deleted": True}
