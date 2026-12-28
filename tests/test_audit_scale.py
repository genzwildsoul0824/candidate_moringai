import asyncio
import threading
import time

import asyncpg
import httpx
import pytest
from conftest import ADMIN, GATEWAY_URL, TEST_URL

from gateway.audit import record_hash


@pytest.fixture
def pages(api):
    def _pages(after=0, **query):
        response = api.get("/audit", params={"after": after, **query}, headers=ADMIN)
        assert response.status_code == 200, response.text
        return response.json()
    return _pages


@pytest.fixture
def verify(api):
    return lambda mode="full": api.get("/audit/verify", params={"mode": mode}).json()


@pytest.fixture
def add(register, call):
    register("echo")
    made = iter(range(10_000))

    def _add(count):
        for _ in range(count):
            n = next(made)
            assert call("echo", {"n": n}, agent=f"agent-{n // 10}").status_code == 200
    return _add


# --- Pages ---

def test_pages_are_stable_while_calls_are_written(register, pages):
    """Check 21."""
    register("echo", max_concurrency=100)

    def write(agent):
        with httpx.Client(base_url=GATEWAY_URL, timeout=30) as client:
            for n in range(10):
                client.post("/calls", json={"tool": "echo", "input": {}}, headers={
                    "X-Agent-ID": f"agent-{agent}", "Idempotency-Key": f"k{n}"})

    writers = [threading.Thread(target=write, args=(n,)) for n in range(20)]
    for w in writers:
        w.start()
    seen, after, read_while_writing = [], 0, 0
    while True:
        writing = any(w.is_alive() for w in writers)
        page = pages(after, limit=7)
        seen += [r["seq"] for r in page["records"]]
        after = page["next_after"]
        read_while_writing += len(page["records"]) if writing else 0
        if not writing and not page["has_more"]:
            break
    assert seen == list(range(1, 201))  # nothing skipped, nothing twice
    assert read_while_writing > 0


def test_filters(sql, register, call, pages):
    register("echo")
    register("people")
    for tool, agent in (("echo", "a"), ("people", "a"), ("echo", "b"), ("echo", "a")):
        call(tool, agent=agent)

    def seqs(**query):
        return [r["seq"] for r in pages(**query)["records"]]

    assert seqs(agent_id="a") == [1, 2, 4]
    assert seqs(tool="echo") == [1, 3, 4]
    assert seqs(agent_id="a", tool="echo") == [1, 4]
    assert seqs(agent_id="a", after=1, limit=1) == [2]
    third = sql("SELECT finished_at FROM audit_log WHERE seq = 3")[0]["finished_at"].isoformat()
    assert seqs(**{"from": third}) == [3, 4] and seqs(to=third) == [1, 2]


def test_last_page_says_so(add, pages):
    add(5)
    first = pages(limit=3)
    assert first["has_more"] is True and first["next_after"] == 3
    last = pages(first["next_after"], limit=3)
    assert last["has_more"] is False and last["next_after"] == 5
    assert pages(5) == {"records": [], "next_after": 5, "has_more": False}


def test_only_the_admin_can_read_and_bad_queries_are_refused(api):
    assert api.get("/audit", headers={"X-Agent-ID": "agent-1"}).status_code == 401
    for query in ({"limit": 0}, {"limit": 501}, {"after": -1}, {"from": "yesterday"},
                  {"from": "2026-01-01T00:00:00"}, {"agent_id": "\0"}):
        assert api.get("/audit", params=query, headers=ADMIN).status_code == 400


# --- Fast verification ---

def test_fast_check_reads_only_new_records(add, verify):
    add(20)
    assert verify("full") == {"status": "ok", "records": 20, "checked": 20, "mode": "full"}
    add(3)
    assert verify("fast") == {"status": "ok", "records": 23, "checked": 3, "mode": "fast"}
    assert verify("fast")["checked"] == 0
    assert verify("full")["checked"] == 23


@pytest.mark.parametrize("damage, problem, seq", [
    ("UPDATE audit_log SET agent_id = 'x' WHERE seq = 8", "edited", 8),
    ("DELETE FROM audit_log WHERE seq = 8", "missing", 8),
    ("DELETE FROM audit_log WHERE seq > 7", "missing", 8),
    ("DELETE FROM audit_log WHERE seq > 3", "missing", 4),  # takes the checkpoint record too
    ("UPDATE audit_log SET agent_id = 'x' WHERE seq = 5", "edited", 5),  # the checkpoint record
])
def test_fast_check_finds_damage_from_the_checkpoint_on(sql, add, verify, damage, problem, seq):
    add(5)
    verify("full")
    add(5)
    sql(damage)
    for mode in ("fast", "full"):
        report = verify(mode)
        assert (report["problem"], report["broken_seq"]) == (problem, seq)


def test_only_the_full_check_finds_damage_before_the_checkpoint(sql, add, verify):
    """The known limit of the fast check, and the reason why full checks still run."""
    add(5)
    verify("full")
    sql("UPDATE audit_log SET agent_id = 'x' WHERE seq = 2")
    assert verify("fast")["status"] == "ok"
    assert verify("full")["broken_seq"] == 2


@pytest.mark.parametrize("forged", [
    "seq = 5, hash = (SELECT hash FROM audit_log WHERE seq = 5)",
    "seq = (SELECT seq FROM audit_head), hash = (SELECT hash FROM audit_head), "
    "mac = (SELECT mac FROM audit_head)",
])
def test_a_forged_checkpoint_cannot_hide_an_edit(sql, add, verify, forged):
    add(2)
    verify("full")
    add(4)
    sql("UPDATE audit_log SET agent_id = 'x' WHERE seq = 4")
    sql(f"UPDATE audit_checkpoint SET {forged}")
    assert verify("fast")["broken_seq"] == 4


def test_a_rewritten_record_with_a_new_hash_is_found(sql, add, verify):
    add(3)
    verify("full")
    row = dict(sql("SELECT * FROM audit_log WHERE seq = 3")[0], agent_id="x")
    sql("UPDATE audit_log SET agent_id = 'x', hash = $1 WHERE seq = 3", record_hash(row))
    assert verify("fast")["broken_seq"] == 3


def test_many_slow_checks_do_not_use_up_the_connections(api, gateway):
    """A lock on the table stands in for a log so large that a check takes seconds."""
    locked, release = threading.Event(), threading.Event()

    async def hold_table():
        conn = await asyncpg.connect(TEST_URL)
        async with conn.transaction():
            await conn.execute("LOCK TABLE audit_log IN ACCESS EXCLUSIVE MODE")
            locked.set()
            await asyncio.to_thread(release.wait, 10)
        await conn.close()

    holder = threading.Thread(target=lambda: asyncio.run(hold_table()))
    holder.start()
    assert locked.wait(5)
    results = []
    checks = [threading.Thread(target=lambda: results.append(
        httpx.get(f"{GATEWAY_URL}/audit/verify", timeout=30).json()["status"])) for _ in range(25)]
    for c in checks:
        c.start()
    time.sleep(1)
    started = time.monotonic()
    healthy = api.get("/health").status_code
    took = time.monotonic() - started
    release.set()
    for thread in (holder, *checks):
        thread.join()
    assert healthy == 200 and took < 0.5
    assert results == ["ok"] * 25


# --- Automatic checks ---

def wait_until(condition, seconds=8):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.05)
    pytest.fail("condition not met in time")


def test_checks_run_by_themselves_and_report_damage(gateway, api, sql, add):
    gateway.kill()
    gateway.start(AUDIT_FAST_INTERVAL_S="1", AUDIT_FULL_INTERVAL_S="3")

    def status(mode):
        return api.get("/audit/status").json().get(mode, {})

    add(5)
    wait_until(lambda: status("fast").get("records") == 5 and status("fast")["checked"] == 0)
    assert "audit log is broken" not in gateway.logs()
    sql("UPDATE audit_log SET agent_id = 'x' WHERE seq = 2")
    wait_until(lambda: status("full").get("broken_seq") == 2)  # only the full check can see it
    assert status("fast")["status"] == "ok"
    assert "audit log is broken" in gateway.logs()


def test_a_restart_does_not_repeat_the_daily_check(gateway, api):
    wait_until(lambda: "full" in api.get("/audit/status").json())
    before = api.get("/audit/status").json()["full"]["checked_at"]
    gateway.kill()
    gateway.start()
    time.sleep(1.2)
    assert api.get("/audit/status").json()["full"]["checked_at"] == before
