import asyncio
import uuid

import httpx
import pytest
from conftest import ADMIN, GATEWAY_URL


def received(stubs, tool="echo"):
    return stubs.get(f"/_stats/{tool}").json()["calls"]


def send_together(requests):
    """Sends (tool, input, key) calls for agent-1 at the same moment."""
    async def run():
        async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=30) as client:
            return await asyncio.gather(*(
                client.post("/calls", json={"tool": tool, "input": data},
                            headers={"X-Agent-ID": "agent-1", "Idempotency-Key": key})
                for tool, data, key in requests))
    return asyncio.run(run())


def test_duplicate_after_the_first_call_finished(stubs, register, call):
    """Check 2, second half."""
    register("echo")
    first = call("echo", {"a": 1, "b": 2}, key="k")
    again = call("echo", {"b": 2, "a": 1}, key="k")  # field order does not matter
    assert first.status_code == again.status_code == 200
    assert first.json() == again.json()
    assert "idempotent-replayed" not in first.headers
    assert again.headers["idempotent-replayed"] == "true"
    assert received(stubs) == 1


def test_duplicates_while_the_first_call_is_running(stubs, sql, register):
    """Check 2, first half: 20 at once, more than the rate limit allows."""
    register("slow")
    responses = send_together([("slow", {"seconds": 1}, "k")] * 20)
    assert {r.status_code for r in responses} == {200}
    assert len({r.text for r in responses}) == 1
    assert received(stubs, "slow") == 1
    assert sql("SELECT count(*) AS n FROM calls")[0]["n"] == 1


def test_failed_result_is_replayed_too(stubs, register, call):
    register("flaky", retry_safe=False)
    stubs.post("/_config/flaky", json={"failure_rate": 1, "failure_kind": "error"})
    first, again = call("flaky", key="k"), call("flaky", key="k")
    assert first.status_code == again.status_code == 502
    assert ({**first.json(), "request_id": 0} == {**again.json(), "request_id": 0})
    assert received(stubs, "flaky") == 1


def test_replay_works_after_a_restart_and_over_the_rate_limit(gateway, stubs, register, call):
    register("echo")
    first = call("echo", key="k")
    for _ in range(9):
        assert call("echo").status_code == 200
    assert call("echo").status_code == 429
    gateway.kill()
    gateway.start()
    assert call("echo", key="k").json() == first.json()
    assert received(stubs) == 10


@pytest.mark.parametrize("change", [
    {"input_schema": {"type": "object", "required": ["new_field"]}},
    {"input_schema": {"type": "object", "properties": {"q": {"type": "integer"}}}},
    {"filters": {"injection": "block"}},
])
def test_repeat_gets_the_original_result_after_the_tool_changed(stubs, register, call, change):
    data = {"q": "how does DROP TABLE work?"}
    register("echo", filters={"injection": "flag"})
    first = call("echo", data, key="k")
    assert first.status_code == 200
    register("echo", **change)
    assert call("echo", data, key="new").status_code == 422  # a new call follows the new rules
    again = call("echo", data, key="k")
    assert again.status_code == 200 and again.json() == first.json()
    assert call("echo", {"q": "other"}, key="k").status_code == 409
    assert received(stubs) == 1


def test_repeat_is_refused_after_the_agent_lost_its_permission(api, register, call):
    register("echo")
    call("echo", key="k")
    api.put("/admin/agents/agent-1/tools/echo", json={"allowed": False}, headers=ADMIN)
    assert call("echo", key="k").status_code == 403


def test_same_key_with_different_input_is_refused(stubs, register, call):
    register("echo")
    register("people")
    assert call("echo", {"pay": 10}, key="k").status_code == 200
    for response in (call("echo", {"pay": 50}, key="k"), call("people", {"pay": 10}, key="k")):
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "idempotency_key_reused"
    assert received(stubs) == 1 and received(stubs, "people") == 0


def test_same_key_for_two_tools_at_once_runs_only_one(stubs, register):
    register("echo")
    register("people")
    responses = send_together([("echo", {}, "k"), ("people", {}, "k")] * 5)
    assert sorted(r.status_code for r in responses) == [200] * 5 + [409] * 5
    assert received(stubs) + received(stubs, "people") == 1


def test_keys_belong_to_one_agent(stubs, register, call):
    register("echo")
    a = call("echo", {"n": 1}, agent="agent-1", key="k")
    b = call("echo", {"n": 2}, agent="agent-2", key="k")
    assert a.status_code == b.status_code == 200
    assert b.json()["result"] == {"echo": {"n": 2}}


def test_a_429_does_not_use_up_the_key(sql, register, call):
    register("echo")
    for _ in range(10):
        call("echo")
    assert call("echo", key="k").status_code == 429
    sql("UPDATE calls SET admitted_at = admitted_at - interval '61 seconds'")
    assert call("echo", key="k").status_code == 200


@pytest.mark.parametrize("headers", [{}, {"Idempotency-Key": ""}, {"Idempotency-Key": "a b"},
                                     {"Idempotency-Key": "x" * 201}])
def test_every_call_needs_a_valid_key(api, stubs, register, headers):
    register("echo")
    response = api.post("/calls", json={"tool": "echo", "input": {}},
                        headers={"X-Agent-ID": "agent-1", **headers})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "idempotency_key_required"
    assert received(stubs) == 0


def test_call_can_be_looked_up_only_by_its_agent(api, register, call):
    register("echo")
    made = call("echo", {"n": 1}).json()
    path = f"/calls/{made['call_id']}"
    assert api.get(path, headers={"X-Agent-ID": "agent-1"}).json() == made
    assert api.get(path, headers={"X-Agent-ID": "agent-2"}).status_code == 404
    assert api.get(f"/calls/{uuid.uuid4()}", headers={"X-Agent-ID": "agent-1"}).status_code == 404


def test_unusual_json_never_leaves_a_call_stuck(api, sql, register):
    """Null characters and lone surrogates break naive storage; NaN is not JSON at all."""
    register("echo")
    register("people")

    def send(tool, raw_input):
        return api.post("/calls", content=f'{{"tool": "{tool}", "input": {raw_input}}}', headers={
            "X-Agent-ID": "agent-1", "Idempotency-Key": uuid.uuid4().hex,
            "Content-Type": "application/json"})

    assert send("echo", r'{"text": "a\u0000b"}').json()["result"] == {"echo": {"text": "a\0b"}}
    assert send("people", r'{"text": "\ud800"}').status_code == 200
    assert send("echo", '{"n": NaN}').status_code == 400
    assert send("echo", '{"n": 1e999}').status_code == 400
    assert {r["state"] for r in sql("SELECT state FROM calls")} == {"succeeded"}
