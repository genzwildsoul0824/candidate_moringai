import asyncio
import json
import time
from collections import Counter

import httpx
import pytest
from conftest import ADMIN, GATEWAY_URL

RECORD = {"record_id": "42"}


@pytest.fixture
def decide(api):
    def _decide(call_id, decision="approve", approver="alice", headers=None):
        headers = {**ADMIN, "X-Approver-ID": approver} if headers is None else headers
        return api.post(f"/admin/calls/{call_id}/{decision}", headers=headers)
    return _decide


@pytest.fixture
def status(api):
    def _status(call_id, agent="agent-1"):
        return api.get(f"/calls/{call_id}", headers={"X-Agent-ID": agent}).json()
    return _status


@pytest.fixture
def ask(register, call):
    """An agent asks for a deletion. Returns the call ID."""
    def _ask(**kwargs):
        register("delete-record", risk_level="destructive", retry_safe=False)
        response = call("delete-record", RECORD, **kwargs)
        assert response.status_code == 202, response.text
        assert response.json()["status"] == "pending_approval"
        return response.json()["call_id"]
    return _ask


def deletions(stubs):
    return stubs.get("/_stats/delete-record").json()["calls"]


def history(sql):
    return [(r["outcome"], r["detail"], r["approver"]) for r in
            sql("SELECT outcome, detail, approver FROM audit_log ORDER BY seq")]


def wait_until(condition, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    pytest.fail("condition not met in time")


def test_runs_only_after_a_person_approves(api, stubs, sql, ask, decide, status):
    call_id = ask()
    time.sleep(0.2)
    assert deletions(stubs) == 0
    waiting = api.get("/admin/approvals", headers=ADMIN).json()["approvals"]
    assert [(w["call_id"], w["agent_id"], w["input"]) for w in waiting] == [
        (call_id, "agent-1", RECORD)]

    assert decide(call_id).status_code == 202
    wait_until(lambda: status(call_id)["status"] == "succeeded")
    assert status(call_id)["result"] == {"deleted": "42"}
    assert deletions(stubs) == 1
    assert history(sql) == [("approved", None, "alice"), ("succeeded", None, None)]
    assert api.get("/audit/verify").json()["status"] == "ok"


@pytest.mark.parametrize("risk", ["read", "write"])
def test_other_tools_run_straight_away(register, call, risk):
    register("echo", risk_level=risk)
    assert call("echo").status_code == 200


def test_risk_level_must_be_chosen(api):
    response = api.put("/admin/tools/echo", headers=ADMIN, json={
        "url": "http://example.com", "input_schema": {}, "retry_safe": True})
    assert response.status_code == 400
    assert response.json()["error"]["details"][0]["field"] == "body.risk_level"


@pytest.mark.parametrize("decision", ["approve", "reject"])
@pytest.mark.parametrize("headers", [
    {"X-Agent-ID": "agent-1"},
    {"X-Approver-ID": "agent-1"},
    {**ADMIN, "X-Approver-ID": "agent-1"},
    {**ADMIN, "X-Approver-ID": "AGENT-1"},
    {**ADMIN, "X-Approver-ID": "alice", "X-Agent-ID": "agent-1"},
], ids=["as agent", "as approver", "with admin token", "other case", "hidden behind a name"])
def test_agent_cannot_decide_on_its_own_call(stubs, sql, ask, decide, status, decision, headers):
    """Check 18, first half."""
    call_id = ask()
    response = decide(call_id, decision, headers=headers)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "self_approval"
    assert status(call_id)["status"] == "pending_approval" and deletions(stubs) == 0
    assert history(sql) == [("approval_refused", "self_approval", "agent-1")]


def test_another_agent_cannot_approve_either(stubs, ask, decide):
    call_id = ask()
    for headers in ({"X-Agent-ID": "agent-2"}, {"X-Approver-ID": "agent-2"}):
        assert decide(call_id, headers=headers).status_code == 401
    assert decide(call_id, headers=ADMIN).status_code == 400  # must say who approves
    assert deletions(stubs) == 0


def test_rejected_call_never_runs(stubs, sql, ask, call, decide, status):
    call_id = ask(key="k")
    assert decide(call_id, "reject").status_code == 200
    assert status(call_id)["status"] == "rejected"
    again = call("delete-record", RECORD, key="k")
    assert again.status_code == 403
    assert again.json()["error"]["code"] == "approval_rejected"
    assert decide(call_id).json()["error"]["code"] == "already_decided"
    assert deletions(stubs) == 0
    assert history(sql) == [("rejected", "approval_rejected", "alice")]


@pytest.mark.parametrize("gateway_down", [False, True])
def test_call_expires_when_nobody_answers(gateway, stubs, sql, ask, call, decide, status,
                                          gateway_down):
    """Check 18, second half."""
    gateway.kill()
    gateway.start(APPROVAL_TTL_MS="400")
    call_id = ask(key="k")
    if gateway_down:
        gateway.kill()
        time.sleep(0.5)
        gateway.start()
    wait_until(lambda: status(call_id)["status"] == "rejected")
    assert decide(call_id).status_code == 409
    again = call("delete-record", RECORD, key="k")
    assert (again.status_code, again.json()["error"]["code"]) == (403, "approval_expired")
    assert deletions(stubs) == 0
    assert history(sql) == [("rejected", "approval_expired", None)]


def test_approving_too_late_is_refused_even_before_the_sweep(stubs, sql, ask, decide):
    call_id = ask()
    sql("UPDATE calls SET approval_expires_at = clock_timestamp() - interval '1 ms'")
    response = decide(call_id)
    assert response.status_code == 409
    assert response.json()["error"]["code"] in ("approval_expired", "already_decided")
    assert deletions(stubs) == 0
    assert history(sql) == [("rejected", "approval_expired", None)]


def test_waiting_call_survives_a_crash(gateway, stubs, ask, decide, status):
    call_id = ask()
    gateway.kill()
    gateway.start()
    assert status(call_id)["status"] == "pending_approval"
    assert decide(call_id).status_code == 202
    wait_until(lambda: status(call_id)["status"] == "succeeded")
    assert deletions(stubs) == 1


def test_many_decisions_at_once_run_it_once(stubs, sql, ask, status):
    call_id = ask()

    async def run():
        async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=30) as client:
            return await asyncio.gather(*(
                client.post(f"/admin/calls/{call_id}/approve",
                            headers={**ADMIN, "X-Approver-ID": f"person-{n}"})
                for n in range(10)))

    assert Counter(r.status_code for r in asyncio.run(run())) == {202: 1, 409: 9}
    wait_until(lambda: status(call_id)["status"] == "succeeded")
    assert deletions(stubs) == 1
    assert [h[0] for h in history(sql)] == ["approved", "succeeded"]


def test_same_key_does_not_ask_twice(api, ask, call):
    call_id = ask(key="k")
    started = time.monotonic()
    again = call("delete-record", RECORD, key="k")
    assert again.status_code == 202 and again.json()["call_id"] == call_id
    assert time.monotonic() - started < 1  # answers at once instead of waiting
    assert len(api.get("/admin/approvals", headers=ADMIN).json()["approvals"]) == 1


def test_permission_removed_while_waiting_stops_the_call(api, stubs, ask, decide, status):
    call_id = ask()
    api.put("/admin/agents/agent-1/tools/delete-record", json={"allowed": False}, headers=ADMIN)
    assert decide(call_id).status_code == 403
    assert status(call_id)["status"] == "pending_approval" and deletions(stubs) == 0


def test_approval_can_be_repeated_when_the_tool_is_busy(sql, register, call, decide, status):
    register("slow", risk_level="destructive", max_concurrency=1)
    first, second = (call("slow", {"seconds": 1}).json()["call_id"] for _ in range(2))
    assert decide(first).status_code == 202
    assert decide(second).json()["error"]["code"] == "tool_busy"
    assert status(second)["status"] == "pending_approval"
    wait_until(lambda: status(first)["status"] == "succeeded")
    assert decide(second).status_code == 202


def test_tool_gets_the_real_input_but_it_is_not_kept(sql, register, call, decide, status):
    data = {"email": "one@example.com"}
    register("echo", risk_level="destructive", filters={"personal_data": "off"})
    call_id = call("echo", data).json()["call_id"]
    assert json.loads(sql("SELECT pending_input FROM calls")[0]["pending_input"]) == data
    decide(call_id)
    wait_until(lambda: status(call_id)["status"] == "succeeded")
    assert status(call_id)["result"] == {"echo": data}
    row = sql("SELECT input, pending_input FROM calls")[0]
    assert row["pending_input"] is None and "@" not in row["input"]
    assert "@" not in str([dict(r) for r in sql("SELECT * FROM audit_log")])
