import json
from pathlib import Path

import pytest
from conftest import ADMIN, ADMIN_TOKEN, STUBS_URL

CUSTOMER = {
    "type": "object",
    "properties": {
        "customer_id": {"type": "integer"},
        "address": {"type": "object", "properties": {"city": {"type": "string"}},
                    "required": ["city"]},
    },
    "required": ["customer_id"],
    "additionalProperties": False,
}
SPEC = {"url": f"{STUBS_URL}/echo", "input_schema": CUSTOMER, "retry_safe": True,
        "risk_level": "read"}


def test_registered_tool_is_listed_without_its_url(api, register):
    assert register("lookup", "echo", input_schema=CUSTOMER).status_code == 201
    body = api.get("/tools", headers={"X-Agent-ID": "agent-1"}).json()
    assert [t["name"] for t in body["tools"]] == ["lookup"]
    assert body["tools"][0]["input_schema"] == CUSTOMER
    assert "url" not in body["tools"][0]


def test_registering_again_updates_the_tool(register):
    assert register("echo").status_code == 201
    updated = register("echo", max_concurrency=9)
    assert updated.status_code == 200 and updated.json()["max_concurrency"] == 9


def test_registered_tool_survives_a_restart(gateway, api, register):
    register("echo")
    gateway.kill()
    gateway.start()
    assert len(api.get("/tools", headers={"X-Agent-ID": "a"}).json()["tools"]) == 1


@pytest.mark.parametrize("headers", [{}, {"X-Admin-Token": "wrong"}, {"X-Agent-ID": "agent-1"}])
def test_only_the_admin_can_register(api, headers):
    response = api.put("/admin/tools/echo", json=SPEC, headers=headers)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "admin_token_required"
    assert ADMIN_TOKEN not in response.text


@pytest.mark.parametrize("change", [
    {"retry_safe": None},
    {"url": "file:///etc/passwd"},
    {"url": "http://user:secret@example.com"},
    {"input_schema": {"type": "nonsense"}},
    {"input_schema": {"$ref": "http://example.com/schema.json"}},
    {"max_concurrency": 0},
    {"unknown_setting": 1},
])
def test_bad_registration_is_rejected(api, change):
    response = api.put("/admin/tools/echo", json={**SPEC, **change}, headers=ADMIN)
    assert response.status_code == 400, response.text


def test_retry_safe_has_no_default(api):
    spec = {k: v for k, v in SPEC.items() if k != "retry_safe"}
    response = api.put("/admin/tools/echo", json=spec, headers=ADMIN)
    assert response.status_code == 400
    assert response.json()["error"]["details"][0]["field"] == "body.retry_safe"


@pytest.mark.parametrize("data, field", [
    ({}, "customer_id"),
    ({"customer_id": "42"}, "customer_id"),
    ({"customer_id": 1, "address": {}}, "address.city"),
    ({"customer_id": 1, "extra": True}, "(root)"),
])
def test_invalid_input_names_the_field_and_never_reaches_the_tool(
        stubs, register, call, data, field):
    """Check 8."""
    register("lookup", "echo", input_schema=CUSTOMER)
    response = call("lookup", data)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "invalid_input"
    assert [d["field"] for d in error["details"]] == [field]
    assert stubs.get("/_stats/echo").json()["calls"] == 0


def test_valid_call_returns_the_tool_result(stubs, register, call):
    register("lookup", "echo", input_schema=CUSTOMER)
    response = call("lookup", {"customer_id": 42})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "succeeded"
    assert body["result"] == {"echo": {"customer_id": 42}}
    assert stubs.get("/_stats/echo").json()["call_ids"] == [body["call_id"]]


def test_unknown_tool_and_missing_agent(api, call):
    assert call("nope").status_code == 404
    response = api.post("/calls", json={"tool": "nope", "input": {}})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "agent_id_required"


def test_tool_timeout_returns_an_error(register, call):
    register("slow", timeout_ms=200)
    response = call("slow", {"seconds": 20})
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "tool_failed"


def test_seed_file_loads_and_keeps_later_changes(gateway, api, register):
    seed = Path(__file__).parent.parent / "seed" / "tools.json"
    gateway.kill()
    gateway.start(SEED_FILE=str(seed))
    listed = api.get("/tools", headers={"X-Agent-ID": "a"}).json()["tools"]
    assert {t["name"] for t in listed} == set(json.loads(seed.read_text())["tools"])

    register("echo", max_concurrency=7)
    gateway.kill()
    gateway.start(SEED_FILE=str(seed))
    listed = api.get("/tools", headers={"X-Agent-ID": "a"}).json()["tools"]
    assert next(t for t in listed if t["name"] == "echo")["max_concurrency"] == 7
