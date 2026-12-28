import json
import time

import httpx
import pytest


def test_health_reports_ok(api):
    response = api.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}


def test_gateway_works_again_after_a_kill(gateway, api):
    gateway.kill()
    with pytest.raises(httpx.TransportError):
        api.get("/health")
    gateway.start()
    assert api.get("/health").status_code == 200


def test_request_id_is_returned_and_logged_as_json(gateway, api):
    response = api.get("/health", headers={"X-Request-ID": "test-123"})
    assert response.headers["x-request-id"] == "test-123"
    lines = [json.loads(line) for line in gateway.logs().splitlines()]
    match = [line for line in lines if line["request_id"] == "test-123"]
    assert match[0]["path"] == "/health" and match[0]["status"] == 200


def test_malformed_request_id_is_replaced(api):
    response = api.get("/health", headers={"X-Request-ID": "bad id with spaces"})
    assert response.headers["x-request-id"] != "bad id with spaces"


def test_stub_counts_calls_and_records_call_ids(stubs):
    stubs.post("/echo", json={"a": 1}, headers={"Idempotency-Key": "call-1"})
    stats = stubs.get("/_stats/echo").json()
    assert stats["calls"] == 1 and stats["call_ids"] == ["call-1"]


def test_flaky_stub_can_be_forced_to_fail_both_ways(stubs):
    stubs.post("/_config/flaky", json={"failure_rate": 1, "failure_kind": "error"})
    assert stubs.post("/flaky", json={}).status_code == 500
    stubs.post("/_config/flaky", json={"failure_kind": "drop"})
    with pytest.raises(httpx.TransportError):
        stubs.post("/flaky", json={})


def test_slow_stub_stops_when_the_caller_hangs_up(stubs):
    with pytest.raises(httpx.ReadTimeout):
        stubs.post("/slow", json={"seconds": 20}, timeout=0.3)
    for _ in range(40):
        if stubs.get("/_stats/slow").json()["in_flight"] == 0:
            return
        time.sleep(0.05)
    pytest.fail("slow stub kept running")
