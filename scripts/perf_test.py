"""Feature 13: sends calls at a fixed rate and measures the gateway, with all checks on.

docker compose run --rm --build tests python scripts/perf_test.py --rate 200 --seconds 300

It starts its own gateway and stub tools, on its own database. The echo tool answers at once,
so the whole time of a call is counted as time the gateway adds. The tool's few milliseconds
are included, which makes the numbers slightly worse than the truth, never better.
"""
import argparse
import asyncio
import os
import time
from collections import Counter
from pathlib import Path

import asyncpg
import httpx

from tests.conftest import ADMIN_URL, Service

DATABASE = "gateway_perf"
DATABASE_URL = ADMIN_URL.rsplit("/", 1)[0] + "/" + DATABASE
GATEWAY, STUBS = "http://127.0.0.1:8300", "http://127.0.0.1:9300"
ADMIN = {"X-Admin-Token": "perf-admin"}


def percentile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * share))]


def usage(pid: int) -> tuple[float, float]:
    """(memory in MB, CPU seconds used so far) of a process."""
    status = Path(f"/proc/{pid}/status").read_text()
    memory = int(status.split("VmRSS:")[1].split()[0]) / 1024
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return memory, (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")


async def watch(pid: int, started: float, samples: list, waits: Counter) -> None:
    """Once a second: memory and CPU of the gateway, and what its database queries wait for."""
    db = await asyncpg.connect(ADMIN_URL)
    try:
        while True:
            samples.append((time.monotonic() - started, *usage(pid)))
            for row in await db.fetch(
                    """SELECT coalesce(wait_event_type || ':' || wait_event, 'working') AS doing
                       FROM pg_stat_activity WHERE datname = $1 AND state = 'active'""", DATABASE):
                waits[row["doing"]] += 1
            await asyncio.sleep(1)
    finally:
        await db.close()


async def run(rate: int, seconds: int, gateway: Service) -> None:
    total = rate * seconds
    # 8 calls a minute for each agent, safely under the limit of 10.
    agents = rate * 60 // 8
    results: list[tuple[float, float, str]] = []
    samples, waits = [], Counter()
    lag = 0.0
    limits = httpx.Limits(max_connections=500, max_keepalive_connections=500)
    async with httpx.AsyncClient(base_url=GATEWAY, timeout=30, limits=limits) as client:
        response = await client.put("/admin/tools/echo", headers=ADMIN, json={
            "url": f"{STUBS}/echo", "retry_safe": True, "risk_level": "read",
            "default_allowed": True, "max_concurrency": 1000,
            "input_schema": {"type": "object", "properties": {"message": {"type": "string"}},
                             "required": ["message"], "additionalProperties": False},
            "output_schema": {"type": "object", "required": ["echo"]}})
        response.raise_for_status()

        started = time.monotonic()

        async def call(n: int, due: float) -> None:
            try:
                r = await client.post(
                    "/calls", json={"tool": "echo", "input": {"message": f"hello {n}"}},
                    headers={"X-Agent-ID": f"agent-{n % agents}", "Idempotency-Key": f"k{n}"})
                outcome = str(r.status_code)
            except httpx.HTTPError as e:
                outcome = type(e).__name__
            # Counted from when the call was due, so falling behind is not hidden.
            results.append((due - started, (time.monotonic() - due) * 1000, outcome))

        watcher = asyncio.create_task(watch(gateway.process.pid, started, samples, waits))
        tasks = set()
        for n in range(total):
            due = started + n / rate
            if (wait := due - time.monotonic()) > 0:
                await asyncio.sleep(wait)
            lag = max(lag, time.monotonic() - due)
            task = asyncio.create_task(call(n, due))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        await asyncio.gather(*tasks)
        took = time.monotonic() - started
        watcher.cancel()
        audit = (await client.get("/audit/verify")).json()

    times = [ms for _, ms, _ in results]
    print(f"\nTarget: {rate} calls/s for {seconds} s, {agents} agents")
    print(f"Finished: {len(results)} calls in {took:.1f} s = {len(results) / took:.0f} calls/s")
    print("Outcomes:", dict(Counter(outcome for *_, outcome in results)))
    print("Time per call: " + ", ".join(
        f"{name} {percentile(times, share):.1f} ms"
        for name, share in (("50%", .5), ("95%", .95), ("99%", .99), ("max", 1))))
    print(f"The load generator was at most {lag * 1000:.0f} ms late")
    part = max(10, seconds // 5)
    for start in range(0, seconds, part):
        ms = [m for due, m, _ in results if start <= due < start + part]
        inside = [s for s in samples if start <= s[0] < start + part]
        cpu = (inside[-1][2] - inside[0][2]) / (inside[-1][0] - inside[0][0]) * 100
        print(f"  {start:>3}-{start + part} s: 95% {percentile(ms, .95):.1f} ms, "
              f"memory {inside[0][1]:.0f} -> {inside[-1][1]:.0f} MB, CPU {cpu:.0f}%")
    print("Database queries, by what they were doing when sampled:", dict(waits.most_common(6)))
    print("Audit log:", audit)


async def recreate_database() -> None:
    db = await asyncpg.connect(ADMIN_URL)
    await db.execute(f"DROP DATABASE IF EXISTS {DATABASE} WITH (FORCE)")
    await db.execute(f"CREATE DATABASE {DATABASE}")
    await db.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rate", type=int, default=200)
    parser.add_argument("--seconds", type=int, default=300)
    args = parser.parse_args()
    asyncio.run(recreate_database())
    stubs = Service("stubs.main:app", STUBS, "/_stats/echo", Path("/tmp/perf-stubs.log"))
    gateway = Service("gateway.main:app", GATEWAY, "/health", Path("/tmp/perf-gateway.log"), {
        "DATABASE_URL": DATABASE_URL, "ADMIN_TOKEN": "perf-admin", "AUDIT_HMAC_KEY": "perf-key",
        "CREDENTIAL_KEY": "ZGV2LW9ubHktY3JlZGVudGlhbC1rZXktMzItYnl0ZXM="})
    try:
        stubs.start()
        gateway.start()
        asyncio.run(run(args.rate, args.seconds, gateway))
    finally:
        gateway.kill()
        stubs.kill()


if __name__ == "__main__":
    main()
