"""Measures full and fast verification on a large audit log, in its own database.

docker compose run --rm --build tests python scripts/audit_benchmark.py 1000000
"""
import asyncio
import os
import sys
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import asyncpg

from gateway.audit import GENESIS, HASHED, init_audit, record_hash, sign_head
from gateway.audit_api import run_check
from gateway.db import connect

ADMIN_URL = os.environ["ADMIN_DATABASE_URL"]
NAME, KEY = "audit_benchmark", "benchmark-key"


def records(first: int, count: int, prev: str):
    now = datetime.now(timezone.utc)
    for seq in range(first, first + count):
        r = dict.fromkeys(HASHED)
        r.update(seq=seq, agent_id=f"agent-{seq % 100}", tool="echo", outcome="succeeded",
                 input='{"message":"hello"}', output='{"echo":{"message":"hello"}}',
                 filters="[]", attempts=1, started_at=now, finished_at=now, prev_hash=prev)
        prev = record_hash(r)
        yield (*r.values(), prev)


async def add(db, first: int, count: int, prev: str) -> str:
    while count:
        batch = list(records(first, min(count, 50_000), prev))
        await db.copy_records_to_table("audit_log", records=batch, columns=[*HASHED, "hash"])
        first, count, prev = first + len(batch), count - len(batch), batch[-1][-1]
    await db.execute("UPDATE audit_head SET seq = $1, hash = $2, mac = $3",
                     first - 1, prev, sign_head(KEY, first - 1, prev))
    return prev


async def main(total: int) -> None:
    admin = await asyncpg.connect(ADMIN_URL)
    await admin.execute(f"DROP DATABASE IF EXISTS {NAME} WITH (FORCE)")
    await admin.execute(f"CREATE DATABASE {NAME}")
    db = await connect(ADMIN_URL.rsplit("/", 1)[0] + "/" + NAME, 5)
    try:
        await init_audit(db, KEY)
        state = SimpleNamespace(db=db, settings=SimpleNamespace(audit_hmac_key=KEY))
        last = await add(db, 1, total, GENESIS)
        for label, mode in (("full", "full"), ("fast, nothing new", "fast")):
            started = time.perf_counter()
            report = await run_check(state, mode)
            print(f"{label}: {time.perf_counter() - started:.3f} s", report, flush=True)
        await add(db, total + 1, 1000, last)
        started = time.perf_counter()
        report = await run_check(state, "fast")
        print(f"fast, 1000 new: {time.perf_counter() - started:.3f} s", report)
    finally:
        await db.close()
        await admin.execute(f"DROP DATABASE IF EXISTS {NAME} WITH (FORCE)")
        await admin.close()


asyncio.run(main(int(sys.argv[1])))
