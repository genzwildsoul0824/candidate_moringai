import asyncio
import threading
import time

import httpx
import pytest
from conftest import GATEWAY_URL, Service, WORKER


def in_background(call, *args, **kwargs):
    """Starts a call that the crash will cut off."""
    def run():
        try:
            call(*args, **kwargs)
        except httpx.TransportError:
            pass
    thread = threading.Thread(target=run)
    thread.start()
    return thread


def wait_for(condition, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    pytest.fail("condition not met in time")


def crash_and_restart(gateway, thread):
    gateway.kill()
    thread.join()
    gateway.start()


@pytest.mark.parametrize("retry_safe", [True, False])
def test_crash_during_an_attempt(gateway, api, stubs, sql, register, call, retry_safe):
    """Check 5: the call ends, says it is unsure, and the tool is not called again."""
    register("slow", retry_safe=retry_safe)
    thread = in_background(call, "slow", {"seconds": 3}, key="k")
    wait_for(lambda: stubs.get("/_stats/slow").json()["calls"] == 1)
    crash_and_restart(gateway, thread)

    response = call("slow", {"seconds": 3}, key="k")
    body = response.json()
    assert response.status_code == 502
    assert body["status"] == "failed" and body["outcome_unknown"] is True
    assert body["error"]["details"]["reason"] == "gateway_crashed"
    assert stubs.get("/_stats/slow").json()["calls"] == 1

    records = sql("SELECT outcome, detail, attempts FROM audit_log")
    assert [tuple(r) for r in records] == [("failed", "gateway_crashed", 1)]
    assert api.get("/audit/verify").json()["status"] == "ok"


@pytest.mark.parametrize("url, unknown", [
    (None, True),                          # the tool answered 500: it may have acted
    ("http://127.0.0.1:1/flaky", False),   # never connected: it cannot have acted
])
def test_crash_while_waiting_to_retry(gateway, stubs, sql, register, call, url, unknown):
    gateway.kill()
    gateway.start(RETRY_BASE_MS="5000")
    register("flaky", **({"url": url} if url else {}))
    stubs.post("/_config/flaky", json={"failure_rate": 1, "failure_kind": "error"})
    thread = in_background(call, "flaky", key="k")
    wait_for(lambda: [r for r in sql("SELECT state, attempts FROM calls")
                      if tuple(r) == ("pending", 1)])
    crash_and_restart(gateway, thread)

    body = call("flaky", key="k").json()
    assert body["status"] == "failed" and body["outcome_unknown"] is unknown
    assert stubs.get("/_stats/flaky").json()["calls"] == (1 if unknown else 0)


def test_crash_under_load_leaves_nothing_stuck_or_unaudited(gateway, api, stubs, sql, register):
    register("slow", max_concurrency=100)

    async def load():
        async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=30) as client:
            return await asyncio.gather(*(
                client.post("/calls", json={"tool": "slow", "input": {"seconds": n / 50}},
                            headers={"X-Agent-ID": f"agent-{n // 10}",
                                     "Idempotency-Key": f"k{n}"})
                for n in range(60)), return_exceptions=True)

    thread = threading.Thread(target=lambda: asyncio.run(load()))
    thread.start()
    wait_for(lambda: sql("SELECT count(*) AS n FROM calls WHERE state = 'succeeded'")[0]["n"] >= 5)
    crash_and_restart(gateway, thread)

    calls = sql("SELECT id, state, attempts, error FROM calls")
    assert {c["state"] for c in calls} == {"succeeded", "failed"}  # both happened, none stuck
    audited = [r["call_id"] for r in sql("SELECT call_id FROM audit_log")]
    assert sorted(audited) == sorted(c["id"] for c in calls)  # exactly one record each
    tool_ids = stubs.get("/_stats/slow").json()["call_ids"]
    assert len(tool_ids) == len(set(tool_ids))
    assert api.get("/audit/verify").json() == {"status": "ok", "records": len(calls), "checked": len(calls),
                         "mode": "full"}


def test_second_gateway_cannot_start_and_close_running_calls(gateway, stubs, register, call,
                                                             tmp_path):
    register("slow")
    results = []
    thread = threading.Thread(target=lambda: results.append(call("slow", {"seconds": 3})))
    thread.start()
    wait_for(lambda: stubs.get("/_stats/slow").json()["calls"] == 1)
    second = Service("gateway.main:app", f"http://127.0.0.1:{8200 + WORKER}", "/health",
                     tmp_path / "second.log", {**gateway.env, "INSTANCE_WAIT_MS": "300"})
    with pytest.raises(RuntimeError, match="another gateway is already using this database"):
        second.start()
    thread.join()
    assert results[0].status_code == 200
