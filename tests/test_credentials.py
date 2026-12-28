import base64
import threading
import time

import pytest
from conftest import ADMIN

from gateway.credentials import Credential

OLD, NEW = "sk-old-1234567890", "sk-new-0987654321"


@pytest.fixture
def set_key(api):
    def _set_key(tool, secret, **settings):
        response = api.put(f"/admin/tools/{tool}/credential", headers=ADMIN,
                           json={"secret": secret, **settings})
        assert response.status_code == 200, response.text
        assert secret not in response.text
        return response.json()
    return _set_key


def headers_seen(stubs, tool, header="authorization"):
    return [h.get(header) for h in stubs.get(f"/_stats/{tool}").json()["headers"]]


def everything_stored(sql):
    tables = ("tools", "tool_credentials", "calls", "audit_log", "permissions")
    return str([dict(r) for table in tables for r in sql(f"SELECT * FROM {table}")])


def test_tool_gets_the_key(stubs, register, call, set_key):
    register("echo")
    set_key("echo", OLD)
    assert call("echo").status_code == 200
    assert headers_seen(stubs, "echo") == [f"Bearer {OLD}"]


def test_another_header_can_be_used(stubs, register, call, set_key):
    register("echo")
    set_key("echo", OLD, header="X-API-Key")
    call("echo")
    assert headers_seen(stubs, "echo", "x-api-key") == [OLD]
    assert headers_seen(stubs, "echo") == [None]


def test_tool_never_gets_the_key_of_another_tool(stubs, register, call, set_key):
    register("echo")
    register("people")
    set_key("echo", OLD)
    call("people")
    assert headers_seen(stubs, "people") == [None]


def test_key_never_appears_anywhere(gateway, api, stubs, sql, register, call, set_key):
    """Check 19, with the most detailed logs and tools that fail or leak in every way."""
    gateway.kill()
    gateway.start(LOG_LEVEL="DEBUG", RETRY_BASE_MS="1")
    seen = []
    for tool in ("echo", "flaky", "slow", "people"):
        seen.append(register(tool, timeout_ms=200).text)
        set_key(tool, OLD)
    stubs.post("/_config/echo", json={"leak": True})
    seen.append(call("echo", {"a": 1}, key="k").text)
    assert "[credential]" in seen[-1]  # the tool did send it back
    seen.append(call("echo", {"a": 1}, key="k").text)
    for kind in ("error", "drop", "reject"):
        stubs.post("/_config/flaky", json={"failure_rate": 1, "failure_kind": kind})
        seen.append(call("flaky").text)
    seen.append(call("slow", {"seconds": 5}).text)
    seen.append(call("people").text)
    seen.append(api.get("/tools", headers={"X-Agent-ID": "agent-1"}).text)
    seen.append(api.put("/admin/tools/echo/credential", headers=ADMIN,
                        json={"secret": OLD + " space"}).text)

    stored = everything_stored(sql)
    assert "leak" not in stored and "credential_guard" in stored
    logs = gateway.logs()
    assert "tool attempt" in logs
    for text in (*seen, stored, logs):
        assert OLD not in text
        assert base64.b64encode(OLD.encode()).decode() not in text


def test_key_is_removed_wherever_the_tool_puts_it():
    key = Credential("Authorization", "12345678")
    leaked = {"a": ["key 12345678!"], "12345678": 1, "n": 12345678, "ok": True, "x": None}
    assert key.remove_from(leaked) == {
        "a": ["key [credential]!"], "[credential]": 1, "n": "[credential]", "ok": True, "x": None}
    assert "12345678" not in repr(key)


def test_key_can_be_replaced_while_a_call_is_running(gateway, stubs, sql, register, call, set_key):
    """The running call keeps the old key, even for its retry. New calls use the new one."""
    gateway.kill()
    gateway.start(RETRY_BASE_MS="700")
    register("flaky")
    set_key("flaky", OLD)
    stubs.post("/_config/flaky", json={"failure_rate": 1, "failure_kind": "error"})
    results = []
    running = threading.Thread(target=lambda: results.append(call("flaky")))
    running.start()
    deadline = time.monotonic() + 5
    while not sql("SELECT 1 FROM calls WHERE state = 'pending' AND attempts = 1"):
        assert time.monotonic() < deadline
        time.sleep(0.02)

    set_key("flaky", NEW)
    stubs.post("/_config/flaky", json={"failure_rate": 0})
    assert call("flaky").status_code == 200
    running.join()
    assert results[0].status_code == 200 and results[0].json()["attempts"] == 2
    assert headers_seen(stubs, "flaky") == [f"Bearer {OLD}", f"Bearer {NEW}", f"Bearer {OLD}"]


def test_unreadable_key_stops_the_call(gateway, stubs, sql, register, call, set_key):
    register("echo", max_concurrency=1)
    set_key("echo", OLD)
    gateway.kill()
    gateway.start(CREDENTIAL_KEY=base64.urlsafe_b64encode(b"x" * 32).decode())
    for _ in range(2):  # twice: the slot is freed as well
        body = call("echo").json()
        assert body["error"]["details"]["reason"] == "credential_unavailable"
        assert body["attempts"] == 0 and body["outcome_unknown"] is False
    assert stubs.get("/_stats/echo").json()["calls"] == 0


def test_key_survives_a_restart_and_a_change_of_the_tool(gateway, stubs, register, call, set_key):
    register("echo")
    set_key("echo", OLD)
    register("echo", max_concurrency=9)
    gateway.kill()
    gateway.start()
    call("echo")
    assert headers_seen(stubs, "echo") == [f"Bearer {OLD}"]


def test_deleted_key_is_not_sent(api, stubs, register, call, set_key):
    register("echo")
    set_key("echo", OLD)
    assert api.delete("/admin/tools/echo/credential", headers=ADMIN).status_code == 200
    call("echo")
    assert headers_seen(stubs, "echo") == [None]


@pytest.mark.parametrize("spec", [
    {}, {"secret": "short"}, {"secret": "has a space"}, {"secret": "line\nbreak-1"},
    {"secret": OLD, "header": "Idempotency-Key"}, {"secret": OLD, "header": "bad header"},
])
def test_bad_credential_is_refused_without_repeating_it(api, register, spec):
    register("echo")
    response = api.put("/admin/tools/echo/credential", headers=ADMIN, json=spec)
    assert response.status_code == 400
    assert OLD not in response.text and "short" not in response.text


def test_only_the_admin_can_set_a_key(api, register):
    register("echo")
    for headers in ({}, {"X-Agent-ID": "agent-1"}):
        response = api.put("/admin/tools/echo/credential", json={"secret": OLD}, headers=headers)
        assert response.status_code == 401
