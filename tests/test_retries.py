import asyncio
import threading
import time
from collections import Counter

import httpx
import pytest
from conftest import GATEWAY_URL


def fail_always(stubs, kind):
    stubs.post("/_config/flaky", json={"failure_rate": 1, "failure_kind": kind})


def test_retries_wait_longer_each_time_then_fail(stubs, register, call):
    register("flaky")
    fail_always(stubs, "error")
    response = call("flaky")
    body = response.json()
    assert response.status_code == 502
    assert body["error"]["code"] == "tool_failed"
    assert body["error"]["details"] == {"reason": "tool_error", "tool_status": 500}
    assert body["status"] == "failed" and body["attempts"] == 3

    stats = stubs.get("/_stats/flaky").json()
    assert stats["call_ids"] == [body["call_id"]] * 3  # the tool can spot repeats
    first_wait, second_wait = (b - a for a, b in zip(stats["times"], stats["times"][1:]))
    assert first_wait >= 0.2 and second_wait >= 0.4 and second_wait > first_wait


def test_number_of_attempts_is_configurable(gateway, stubs, register, call):
    gateway.kill()
    gateway.start(MAX_ATTEMPTS="5", RETRY_BASE_MS="1")
    register("flaky")
    fail_always(stubs, "drop")
    assert call("flaky").json()["attempts"] == 5
    assert stubs.get("/_stats/flaky").json()["calls"] == 5


def test_a_retry_can_succeed(stubs, register, call):
    register("flaky")
    fail_always(stubs, "error")
    timer = threading.Timer(0.1, lambda: httpx.post(
        str(stubs.base_url) + "/_config/flaky", json={"failure_rate": 0}))
    timer.start()
    response = call("flaky")
    assert response.status_code == 200
    assert response.json()["attempts"] == 2 and response.json()["outcome_unknown"] is False


def test_many_calls_to_the_30_percent_tool_all_finish(gateway, stubs, sql, register):
    """Check 3. The breaker is out of the way: 5 failures in a row can happen by chance."""
    gateway.kill()
    gateway.start(BREAKER_FAILURES="1000")
    register("flaky", max_concurrency=100)

    async def run():
        async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=30) as client:
            return await asyncio.gather(*(
                client.post("/calls", json={"tool": "flaky", "input": {}}, headers={
                    "X-Agent-ID": f"agent-{n // 10}", "Idempotency-Key": f"k{n}"})
                for n in range(100)))

    responses = asyncio.run(run())
    results = Counter(r.status_code for r in responses)
    assert set(results) <= {200, 502} and results[200] > 80
    states = Counter(r["state"] for r in sql("SELECT state FROM calls"))
    assert states == Counter({"succeeded": results[200], "failed": results[502]})
    attempts = sum(r.json()["attempts"] for r in responses)
    assert stubs.get("/_stats/flaky").json()["calls"] == attempts > 100


def test_tool_4xx_is_not_retried(stubs, register, call):
    register("flaky")
    fail_always(stubs, "reject")
    body = call("flaky").json()
    assert body["error"]["details"] == {"reason": "tool_rejected", "tool_status": 422}
    assert body["attempts"] == 1 and body["outcome_unknown"] is False
    assert stubs.get("/_stats/flaky").json()["calls"] == 1


@pytest.mark.parametrize("kind, reason", [("error", "tool_error"), ("drop", "connection_dropped")])
def test_critical_tool_is_never_sent_twice(stubs, register, call, kind, reason):
    """The '$10 to Bob' rule: if the tool may have acted, stop and say so."""
    register("flaky", retry_safe=False)
    fail_always(stubs, kind)
    response = call("flaky")
    body = response.json()
    assert response.status_code == 502
    assert body["error"]["details"]["reason"] == reason
    assert body["attempts"] == 1 and body["outcome_unknown"] is True
    assert stubs.get("/_stats/flaky").json()["calls"] == 1


def test_critical_tool_is_not_retried_after_a_timeout(stubs, register, call):
    register("slow", retry_safe=False, timeout_ms=200)
    body = call("slow", {"seconds": 5}).json()
    assert body["error"]["details"]["reason"] == "timeout"
    assert body["attempts"] == 1 and body["outcome_unknown"] is True
    assert stubs.get("/_stats/slow").json()["calls"] == 1


def test_connection_refused_is_retried_even_for_a_critical_tool(register, call):
    """The request never left the gateway, so nothing can have run."""
    register("payment", retry_safe=False, url="http://127.0.0.1:1/payment")
    body = call("payment").json()
    assert body["error"]["details"]["reason"] == "connection_failed"
    assert body["attempts"] == 3 and body["outcome_unknown"] is False


def test_gateway_stays_responsive_while_slow_calls_time_out(api, register, call):
    """Check 4."""
    register("slow", timeout_ms=2000, retry_safe=False)
    register("echo")
    responses = []

    def slow_call(key):
        with httpx.Client(base_url=GATEWAY_URL, timeout=30) as client:
            responses.append(client.post(
                "/calls", json={"tool": "slow", "input": {"seconds": 20}},
                headers={"X-Agent-ID": "agent-1", "Idempotency-Key": key}))

    threads = [threading.Thread(target=slow_call, args=(f"slow-{n}",)) for n in range(5)]
    for t in threads:
        t.start()
    time.sleep(0.5)
    started = time.monotonic()
    assert api.get("/health").status_code == 200
    assert call("echo").status_code == 200
    assert time.monotonic() - started < 1
    assert all(t.is_alive() for t in threads)  # the slow calls really were in flight
    for t in threads:
        t.join()
    assert {r.json()["error"]["details"]["reason"] for r in responses} == {"timeout"}
