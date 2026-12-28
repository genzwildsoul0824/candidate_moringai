"""Feature 1: registering tools and checking input against their JSON Schema."""
import json
from typing import Annotated, Literal
from urllib.parse import urlsplit

import asyncpg
from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import JSONResponse
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator
from referencing import Registry

from gateway.auth import AgentId, require_admin
from gateway.errors import ApiError
from gateway.filters import check_settings

router = APIRouter()
TOOL_NAME_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}$"
ToolName = Annotated[str, Path(pattern=TOOL_NAME_PATTERN)]
MAX_REPORTED_ERRORS = 20


def _refs(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("$ref", "$dynamicRef") and isinstance(value, str):
                yield value
            yield from _refs(value)
    elif isinstance(node, list):
        for value in node:
            yield from _refs(value)


class ToolSpec(BaseModel):
    # Unknown fields are refused, so a typo in a setting is never silently ignored.
    model_config = ConfigDict(extra="forbid")

    url: str
    input_schema: dict
    risk_level: Literal["read", "write", "destructive"]  # required, like retry_safe
    retry_safe: StrictBool  # required on purpose: the tool's owner has to decide
    output_schema: dict | None = None
    filters: dict[str, str] = {}
    default_allowed: StrictBool = False  # opt-in: new agents get nothing by accident
    max_concurrency: int = Field(default=5, ge=1, le=1000)
    timeout_ms: int | None = Field(default=None, ge=1, le=600_000)

    @field_validator("url")
    @classmethod
    def _check_url(cls, url: str) -> str:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("must be an http or https URL")
        if parts.username or parts.password:
            raise ValueError("must not contain a username or password")
        return url

    @field_validator("filters")
    @classmethod
    def _check_filters(cls, settings: dict) -> dict:
        return check_settings(settings)

    @field_validator("input_schema", "output_schema")
    @classmethod
    def _check_schema(cls, schema: dict | None) -> dict | None:
        if schema is None:
            return None
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError as e:
            raise ValueError(f"not a valid JSON Schema: {e.message[:200]}") from None
        if any(not ref.startswith("#") for ref in _refs(schema)):
            raise ValueError("$ref may only point inside the same schema")
        return schema


def _field(error) -> str:
    path = [str(p) for p in error.absolute_path]
    if error.validator == "required":
        # The error sits on the parent object, so name the missing field itself.
        missing = [f for f in error.validator_value if f not in error.instance]
        path.append(next((f for f in missing if error.message.startswith(repr(f))), missing[0]))
    return ".".join(path) or "(root)"


def check_input(schema: dict, data: dict) -> None:
    """Raises a 422 naming each wrong field. The empty Registry prevents remote $ref lookups."""
    errors = Draft202012Validator(schema, registry=Registry()).iter_errors(data)
    details = []
    for error in errors:
        details.append({"field": _field(error), "message": error.message[:200]})
        if len(details) == MAX_REPORTED_ERRORS:
            break
    if details:
        raise ApiError(422, "invalid_input", "The input does not match the tool's schema", details)


async def get_tool(db, name: str) -> asyncpg.Record:
    tool = await db.fetchrow("SELECT * FROM tools WHERE name = $1", name)
    if tool is None:
        raise ApiError(404, "tool_not_found", "No tool is registered with this name")
    return tool


_INSERT = """
    INSERT INTO tools (name, url, input_schema, retry_safe, default_allowed,
                       max_concurrency, timeout_ms, output_schema, filters, risk_level)
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
"""
_UPSERT = _INSERT + """
    ON CONFLICT (name) DO UPDATE SET
        url = excluded.url, input_schema = excluded.input_schema,
        retry_safe = excluded.retry_safe, default_allowed = excluded.default_allowed,
        max_concurrency = excluded.max_concurrency, timeout_ms = excluded.timeout_ms,
        output_schema = excluded.output_schema, filters = excluded.filters,
        risk_level = excluded.risk_level, updated_at = now()
    RETURNING *, (xmax = 0) AS created
"""


def _values(name: str, spec: ToolSpec) -> tuple:
    return (name, spec.url, spec.input_schema, spec.retry_safe,
            spec.default_allowed, spec.max_concurrency, spec.timeout_ms, spec.output_schema, spec.filters,
            spec.risk_level)


async def load_seed(db, path: str) -> None:
    """Adds missing tools and rules only, so changes made through the API survive a restart."""
    with open(path, encoding="utf-8") as f:
        seed = json.load(f)
    for name, spec in seed["tools"].items():
        await db.execute(_INSERT + " ON CONFLICT (name) DO NOTHING",
                         *_values(name, ToolSpec.model_validate(spec)))
    for agent_id, tools in seed["permissions"].items():
        for tool in tools:
            await db.execute(
                """INSERT INTO permissions (agent_id, tool, allowed) VALUES ($1, $2, true)
                   ON CONFLICT DO NOTHING""", agent_id, tool)


def _public(tool) -> dict:
    """What agents see. The internal URL and the filter settings are left out."""
    return {k: tool[k] for k in
            ("name", "input_schema", "output_schema", "risk_level", "retry_safe", "max_concurrency", "timeout_ms")}


@router.put("/admin/tools/{name}", dependencies=[Depends(require_admin)])
async def put_tool(name: ToolName, spec: ToolSpec, request: Request):
    tool = await request.app.state.db.fetchrow(_UPSERT, *_values(name, spec))
    return JSONResponse({**_public(tool), "url": tool["url"],
                         "default_allowed": tool["default_allowed"], "filters": tool["filters"]},
                        status_code=201 if tool["created"] else 200)


@router.get("/tools")
async def list_tools(request: Request, agent_id: AgentId):
    """Every registered tool, and whether this agent may use it."""
    tools = await request.app.state.db.fetch(
        """SELECT t.*, coalesce(p.allowed, t.default_allowed) AS allowed
           FROM tools t LEFT JOIN permissions p ON p.tool = t.name AND p.agent_id = $1
           ORDER BY t.name""", agent_id)
    return {"tools": [{**_public(t), "allowed": t["allowed"]} for t in tools]}
