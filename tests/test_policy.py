import asyncio
from collections import Counter

import httpx
import pytest
from conftest import ADMIN, GATEWAY_URL


def allow(api, agent, tool, allowed=True):
    response = api.put(f"/admin/agents/{agent}/tools/{tool}",
                       json={"allowed": allowed}, headers=ADMIN)
    assert response.status_code == 200, response.text


def calls_received(stubs, tool="echo"):
    return stubs.get(f"/_stats/{tool}").json()["calls"]


def test_tool_is_blocked_until_the_admin_allows_it(api, stubs, register, call):
    """Check 9."""
    register("echo", default_allowed=False)
    response = call("echo")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "tool_not_allowed"
    assert calls_received(stubs) == 0

    allow(api, "agent-1", "echo")
    assert call("echo").status_code == 200
    assert call("echo", agent="agent-2").status_code == 403


def test_tools_are_not_default_unless_the_admin_says_so(register):
    assert register("echo", default_allowed=None).json()["default_allowed"] is False


def test_new_agent_can_use_default_tools(register, call):
    register("echo", default_allowed=True)
    assert call("echo", agent="brand-new").status_code == 200


def test_admin_can_block_one_agent_from_a_default_tool(api, register, call):
    register("echo", default_allowed=True)
    allow(api, "agent-1", "echo", allowed=False)
    assert call("echo", agent="agent-1").status_code == 403
    assert call("echo", agent="agent-2").status_code == 200


def test_tool_list_shows_what_the_agent_may_use(api, register):
    register("echo", default_allowed=True)
    register("people", default_allowed=False)
    register("flaky", default_allowed=False)
    allow(api, "agent-1", "flaky")
    tools = api.get("/tools", headers={"X-Agent-ID": "agent-1"}).json()["tools"]
    assert {t["name"]: t["allowed"] for t in tools} == {
        "echo": True, "flaky": True, "people": False}


def test_agent_cannot_give_itself_permission(api, register):
    register("echo", default_allowed=False)
    response = api.put("/admin/agents/agent-1/tools/echo", json={"allowed": True},
                       headers={"X-Agent-ID": "agent-1"})
    assert response.status_code == 401


def test_schema_details_are_hidden_from_an_agent_without_permission(register, call):
    register("echo", default_allowed=False,
             input_schema={"type": "object", "required": ["secret_field"]})
    response = call("echo", {})
    assert response.status_code == 403 and "secret_field" not in response.text


@pytest.mark.parametrize("attempt", range(3))
def test_50_calls_at_once_let_exactly_10_through(stubs, register, attempt):
    """Check 1."""
    register("echo", max_concurrency=100)

    async def burst():
        async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=30) as client:
            return await asyncio.gather(*(
                client.post("/calls", json={"tool": "echo", "input": {"n": n}},
                            headers={"X-Agent-ID": "agent-1", "Idempotency-Key": f"k{n}"})
                for n in range(50)))

    responses = asyncio.run(burst())
    assert Counter(r.status_code for r in responses) == {200: 10, 429: 40}
    assert calls_received(stubs) == 10
    rejected = next(r for r in responses if r.status_code == 429)
    assert rejected.json()["error"]["code"] == "rate_limited"
    assert 55 <= int(rejected.headers["retry-after"]) <= 60


def test_limit_is_separate_for_each_agent_and_tool(register, call):
    register("echo")
    register("people")
    assert [call("echo").status_code for _ in range(11)] == [200] * 10 + [429]
    assert call("echo", agent="agent-2").status_code == 200
    assert call("people").status_code == 200


def test_limit_still_holds_after_a_crash(gateway, register, call):
    register("echo")
    assert [call("echo").status_code for _ in range(10)] == [200] * 10
    gateway.kill()
    gateway.start()
    assert call("echo").status_code == 429


def test_window_slides(sql, register, call):
    """Moves stored calls back in time instead of waiting a minute."""
    register("echo")
    for _ in range(10):
        call("echo")
    sql("UPDATE calls SET admitted_at = admitted_at - interval '40 seconds'")
    assert call("echo").status_code == 429

    # Four calls leave the window, so exactly four more fit.
    sql("""UPDATE calls SET admitted_at = admitted_at - interval '30 seconds'
           WHERE id IN (SELECT id FROM calls ORDER BY admitted_at LIMIT 4)""")
    assert [call("echo").status_code for _ in range(5)] == [200] * 4 + [429]


def test_rejected_calls_do_not_use_quota(sql, register, call):
    register("echo", input_schema={"type": "object", "required": ["a"]})
    for _ in range(12):
        assert call("echo", {}).status_code == 422
    assert [call("echo", {"a": 1}).status_code for _ in range(12)] == [200] * 10 + [429] * 2
    assert sql("SELECT count(*) AS n FROM calls")[0]["n"] == 10
