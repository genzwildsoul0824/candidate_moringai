import asyncio
import json

import asyncpg
import httpx
import pytest
from conftest import GATEWAY_URL

from gateway.audit import record_hash


@pytest.fixture
def verify(api):
    def _verify():
        response = api.get("/audit/verify")
        assert response.status_code == 200
        return response.json()
    return _verify


@pytest.fixture
def six_records(register, call, verify):
    register("echo")
    for n in range(6):
        assert call("echo", {"n": n}).status_code == 200
    assert verify() == {"status": "ok", "records": 6, "checked": 6,
                         "mode": "full"}


def test_new_log_is_ok(verify):
    assert verify() == {"status": "ok", "records": 0, "checked": 0,
                         "mode": "full"}


def test_record_says_who_what_and_how_it_ended(sql, register, call):
    register("echo")
    made = call("echo", {"n": 1}, agent="agent-7").json()
    r = sql("SELECT * FROM audit_log")[0]
    assert (r["agent_id"], r["tool"], r["outcome"], r["attempts"]) == (
        "agent-7", "echo", "succeeded", 1)
    assert str(r["call_id"]) == made["call_id"]
    assert json.loads(r["input"]) == {"n": 1}
    assert json.loads(r["output"]) == {"echo": {"n": 1}}
    assert r["started_at"] < r["finished_at"] and r["request_id"]


def test_rejected_calls_are_audited(sql, register, call, verify):
    register("echo", input_schema={"type": "object", "properties": {"n": {"type": "integer"}}})
    register("people", default_allowed=False)
    call("echo", {"n": "bad"})
    call("people")
    call("nope")
    call("echo", {"n": 0}, key="k")
    call("echo", {"n": 1}, key="k")
    for _ in range(10):
        call("echo", {"n": 2})
    records = sql("SELECT detail, call_id FROM audit_log WHERE outcome = 'rejected' ORDER BY seq")
    assert [r["detail"] for r in records] == [
        "invalid_input", "tool_not_allowed", "tool_not_found", "idempotency_key_reused",
        "rate_limited"]
    assert all(r["call_id"] is None for r in records)
    assert verify()["status"] == "ok"


def test_repeats_of_a_key_add_no_record(sql, register, call):
    register("echo")
    for _ in range(3):
        call("echo", key="k")
    assert sql("SELECT count(*) AS n FROM audit_log")[0]["n"] == 1


def test_personal_data_is_masked_in_the_database(sql, register, call):
    register("people")
    call("people", {"note": "ask me@example.com or (555) 010-0199"})
    stored = str([dict(r) for r in sql("SELECT input, output FROM audit_log")])
    stored += str([dict(r) for r in sql("SELECT input FROM calls")])
    assert "@example" not in stored and "010-0" not in stored
    assert "[email]" in stored and "[phone]" in stored


@pytest.mark.parametrize("change", [
    "agent_id = 'someone-else'", "tool = 'other'", "input = '{}'", "outcome = 'failed'",
    "detail = 'x'", "output = 'null'", "approver = 'bob'", "filters = '[{}]'", "attempts = 9", "request_id = 'x'", "call_id = NULL",
    "started_at = started_at + interval '1 microsecond'",
    "finished_at = finished_at - interval '1 day'", "hash = repeat('a', 64)",
])
def test_any_edit_is_reported(six_records, sql, verify, change):
    """Check 6."""
    sql(f"UPDATE audit_log SET {change} WHERE seq = 3")
    report = verify()
    assert (report["status"], report["broken_seq"], report["problem"]) == ("broken", 3, "edited")


@pytest.mark.parametrize("seq", [3, 6])
def test_edit_with_a_recalculated_hash_is_reported(six_records, sql, verify, seq):
    row = dict(sql("SELECT * FROM audit_log WHERE seq = $1", seq)[0], agent_id="someone-else")
    sql("UPDATE audit_log SET agent_id = 'someone-else', hash = $1 WHERE seq = $2",
        record_hash(row), seq)
    report = verify()
    assert (report["broken_seq"], report["problem"]) == (seq, "edited")


@pytest.mark.parametrize("deleted, first_missing", [
    ("seq = 3", 3),   # check 7
    ("seq = 1", 1),
    ("seq > 3", 4),   # check 20: the newest three
    ("true", 1),
])
def test_deleted_records_are_reported(six_records, sql, verify, call, deleted, first_missing):
    sql(f"DELETE FROM audit_log WHERE {deleted}")
    report = verify()
    assert (report["broken_seq"], report["problem"]) == (first_missing, "missing")
    call("echo")  # later calls must not hide it
    assert verify()["broken_seq"] == first_missing


def test_moving_the_head_back_cannot_hide_a_deletion(six_records, sql, verify, call):
    sql("DELETE FROM audit_log WHERE seq > 3")
    sql("UPDATE audit_head SET seq = 3, hash = (SELECT hash FROM audit_log WHERE seq = 3)")
    assert verify()["problem"] == "head_changed"
    assert call("echo").status_code == 200  # the gateway keeps working ...
    assert verify()["problem"] == "head_changed"  # ... but never re-signs a changed head


def test_gateway_keeps_working_after_the_head_is_deleted(
        six_records, gateway, sql, register, verify):
    sql("DELETE FROM audit_head")
    assert verify()["problem"] == "head_changed"
    gateway.kill()
    gateway.start()

    async def burst():  # many at once: only one of them may put a head back
        async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=30) as client:
            return await asyncio.gather(*(
                client.post("/calls", json={"tool": "echo", "input": {}}, headers={
                    "X-Agent-ID": f"late-{n}", "Idempotency-Key": "k"}) for n in range(5)))

    assert {r.status_code for r in asyncio.run(burst())} == {200}
    assert sql("SELECT max(seq) AS seq, count(*) AS n FROM audit_log")[0] == (11, 11)
    assert verify()["problem"] == "head_changed"  # the evidence stays


def test_50_writers_at_once_never_fork_the_chain(sql, register, verify):
    register("echo", max_concurrency=100)

    async def burst():
        async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=30) as client:
            return await asyncio.gather(*(
                client.post("/calls", json={"tool": "echo", "input": {"n": n}}, headers={
                    "X-Agent-ID": f"agent-{n}", "Idempotency-Key": "k"})
                for n in range(50)))

    assert {r.status_code for r in asyncio.run(burst())} == {200}
    assert verify() == {"status": "ok", "records": 50, "checked": 50,
                         "mode": "full"}
    with pytest.raises(asyncpg.UniqueViolationError):  # the database refuses a fork as well
        sql("UPDATE audit_log SET prev_hash = (SELECT prev_hash FROM audit_log WHERE seq = 5) "
            "WHERE seq = 6")
