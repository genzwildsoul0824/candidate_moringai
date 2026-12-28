import asyncio
import threading
import time
from collections import Counter

import httpx
import pytest
from conftest import GATEWAY_URL


def send_together(tool, data, count, prefix="k"):
    """Sends calls at the same moment, 10 per agent so the rate limit stays out of the way."""
    async def run():
        async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=30) as client:
            return await asyncio.gather(*(
                client.post("/calls", json={"tool": tool, "input": data}, headers={
                    "X-Agent-ID": f"{prefix}-{n // 10}", "Idempotency-Key": f"{prefix}{n}"})
                for n in range(count)))
    return asyncio.run(run())


def received(stubs, tool="flaky"):
    return stubs.get(f"/_stats/{tool}").json()["calls"]


def fail(stubs, rate=1, kind="error"):
    stubs.post("/_config/flaky", json={"failure_rate": rate, "failure_kind": kind})


def restart(gateway, **env):
    gateway.kill()
    gateway.start(**env)


def wait_for(condition, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    pytest.fail("condition not met in time")


def in_background(call, *args, **kwargs):
    results = []

    def run():
        try:
            results.append(call(*args, **kwargs))
        except httpx.TransportError:
            pass  # the test killed the gateway
    thread = threading.Thread(target=run)
    thread.start()
    return thread, results


# --- Cap ---

@pytest.mark.parametrize("attempt", range(3))
def test_20_slow_calls_never_exceed_the_cap_of_5(stubs, sql, register, attempt):
    """Check 10."""
    register("slow", max_concurrency=5)
    responses = send_together("slow", {"seconds": 1}, 20)
    assert Counter(r.status_code for r in responses) == {200: 5, 503: 15}
    assert stubs.get("/_stats/slow").json()["peak_in_flight"] == 5
    assert received(stubs, "slow") == 5
    busy = next(r for r in responses if r.status_code == 503)
    assert busy.json()["error"]["code"] == "tool_busy" and busy.headers["retry-after"] == "1"
    audited = sql("SELECT count(*) AS n FROM audit_log WHERE detail = 'tool_busy'")
    assert audited[0]["n"] == 15


def test_a_503_uses_neither_the_key_nor_the_rate_limit(sql, register, call):
    register("slow", max_concurrency=1)
    thread, _ = in_background(call, "slow", {"seconds": 1}, agent="other")
    wait_for(lambda: sql("SELECT 1 FROM calls WHERE holds_slot"))
    for _ in range(12):
        assert call("slow", {"seconds": 0}, key="k").status_code == 503
    thread.join()
    assert call("slow", {"seconds": 0}, key="k").status_code == 200


def test_every_ending_frees_the_slot(stubs, register, call):
    register("flaky", max_concurrency=1, retry_safe=False)
    register("slow", max_concurrency=1, retry_safe=False, timeout_ms=100)
    register("hostile", max_concurrency=1)
    stubs.post("/_config/hostile", json={"mode": "injection"})
    for kind in ("error", "drop", "reject"):
        fail(stubs, kind=kind)
        assert call("flaky").json()["status"] == "failed"
    for _ in range(2):
        assert call("slow", {"seconds": 5}).json()["error"]["details"]["reason"] == "timeout"
        assert call("hostile").json()["error"]["code"] == "output_blocked"


def test_a_crash_frees_the_slot(gateway, stubs, register, call):
    register("slow", max_concurrency=1)
    thread, _ = in_background(call, "slow", {"seconds": 5})
    wait_for(lambda: received(stubs, "slow") == 1)
    assert call("slow", {"seconds": 0}).status_code == 503
    gateway.kill()
    thread.join()
    gateway.start()
    assert call("slow", {"seconds": 0}).status_code == 200


def test_a_retry_needs_a_free_slot_again(gateway, stubs, sql, register, call):
    """The slot is given up during backoff. If another call has it, that try is lost."""
    restart(gateway, RETRY_BASE_MS="300")
    register("tool", "flaky", max_concurrency=1)
    fail(stubs)
    first, results = in_background(call, "tool", {}, key="first")
    wait_for(lambda: sql("SELECT 1 FROM calls WHERE state = 'pending' AND NOT holds_slot"))
    register("tool", "slow", max_concurrency=1)
    second = call("tool", {"seconds": 3}, agent="agent-2")
    first.join()
    assert second.status_code == 200
    body = results[0].json()
    assert body["error"]["details"]["reason"] == "tool_busy" and body["attempts"] == 1
    assert body["outcome_unknown"] is True  # its only attempt got a 500
    assert received(stubs) == 1


# --- Circuit breaker ---

def test_circuit_opens_then_recovers(gateway, stubs, sql, register, call):
    """Check 11."""
    restart(gateway, BREAKER_COOLDOWN_MS="1000")
    register("flaky", retry_safe=False)
    fail(stubs)
    assert [call("flaky").status_code for _ in range(5)] == [502] * 5
    rejected = [call("flaky") for _ in range(4)]
    assert {r.status_code for r in rejected} == {503}
    assert rejected[0].json()["error"]["code"] == "circuit_open"
    assert int(rejected[0].headers["retry-after"]) >= 1
    assert received(stubs) == 5  # the rejected calls never reached the tool
    audited = sql("SELECT count(*) AS n FROM audit_log WHERE detail = 'circuit_open'")
    assert audited[0]["n"] == 4

    fail(stubs, rate=0)
    time.sleep(1.1)
    assert [call("flaky", agent="agent-2").status_code for _ in range(3)] == [200] * 3


def test_only_one_call_tests_the_tool_after_the_cooldown(gateway, stubs, register, call):
    restart(gateway, BREAKER_COOLDOWN_MS="300")
    register("tool", "flaky", retry_safe=False, max_concurrency=50)
    fail(stubs)
    for _ in range(5):
        call("tool")
    register("tool", "slow", max_concurrency=50)
    time.sleep(0.4)
    responses = send_together("tool", {"seconds": 1}, 10, "probe")
    assert Counter(r.status_code for r in responses) == {200: 1, 503: 9}
    assert received(stubs, "slow") == 1
    after = send_together("tool", {"seconds": 0}, 10, "after")
    assert {r.status_code for r in after} == {200}


def test_a_failed_test_call_opens_the_circuit_again(gateway, stubs, register, call):
    restart(gateway, BREAKER_COOLDOWN_MS="500", RETRY_BASE_MS="1")
    register("flaky", retry_safe=True)
    fail(stubs)
    while call("flaky").status_code != 503:
        pass
    before = received(stubs)
    time.sleep(0.6)
    assert call("flaky", agent="agent-2").status_code == 502
    assert received(stubs) == before + 1  # one attempt: its own retry was refused too
    assert call("flaky", agent="agent-2").status_code == 503


def test_retries_stop_when_the_circuit_opens(gateway, stubs, register, call):
    restart(gateway, MAX_ATTEMPTS="10", RETRY_BASE_MS="1")
    register("flaky")
    fail(stubs)
    body = call("flaky").json()
    assert body["attempts"] == received(stubs) == 5
    assert body["error"]["details"]["reason"] == "circuit_open"


def test_only_failures_in_a_row_open_the_circuit(stubs, register, call):
    register("flaky", retry_safe=False)
    for agent in ("agent-1", "agent-2"):
        fail(stubs)
        assert [call("flaky", agent=agent).status_code for _ in range(4)] == [502] * 4
        fail(stubs, rate=0)
        assert call("flaky", agent=agent).status_code == 200


def test_tool_4xx_does_not_open_the_circuit(stubs, register, call):
    register("flaky")
    fail(stubs, kind="reject")
    assert {call("flaky").status_code for _ in range(8)} == {502}
    assert received(stubs) == 8


def test_one_broken_tool_does_not_affect_another(stubs, register, call):
    register("flaky", retry_safe=False)
    register("echo")
    fail(stubs)
    for _ in range(5):
        call("flaky")
    assert call("flaky").status_code == 503 and call("echo").status_code == 200


def test_circuit_stays_open_after_a_restart(gateway, stubs, register, call):
    register("flaky", retry_safe=False)
    fail(stubs)
    for _ in range(5):
        call("flaky")
    restart(gateway)
    assert call("flaky").status_code == 503 and received(stubs) == 5


def test_a_crash_during_the_test_call_does_not_block_the_tool_forever(
        gateway, stubs, register, call):
    restart(gateway, BREAKER_COOLDOWN_MS="100")
    register("tool", "flaky", retry_safe=False)
    fail(stubs)
    for _ in range(5):
        call("tool")
    register("tool", "slow")
    time.sleep(0.2)
    thread, _ = in_background(call, "tool", {"seconds": 5})
    wait_for(lambda: received(stubs, "slow") == 1)
    gateway.kill()
    thread.join()
    gateway.start()
    assert call("tool", {"seconds": 0}).status_code == 200
