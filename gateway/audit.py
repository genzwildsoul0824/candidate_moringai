"""Feature 6: an audit log that shows if someone edited or deleted a record.

Each record holds the hash of the one before it, so changing or removing any record breaks
the chain. audit_head remembers the newest record and is signed with a key that is not in
the database, so removing the newest records shows too.
"""
import hashlib
import hmac
import json
from datetime import datetime, timezone

import asyncpg

from gateway.logs import log, request_id_var
from gateway.masking import mask

GENESIS = "0" * 64
# Every column except the hash itself. Anything left out could be edited unnoticed.
HASHED = ("seq", "call_id", "request_id", "agent_id", "tool", "input", "outcome", "detail",
          "approver", "output", "filters", "attempts", "started_at", "finished_at", "prev_hash")


def record_hash(record) -> str:
    def plain(value):
        if isinstance(value, datetime):
            return value.astimezone(timezone.utc).isoformat()
        return value if value is None or isinstance(value, int) else str(value)
    text = json.dumps([plain(record[name]) for name in HASHED])
    return hashlib.sha256(text.encode()).hexdigest()


def sign_head(key: str, seq: int, last_hash: str) -> str:
    return hmac.new(key.encode(), f"{seq}:{last_hash}".encode(), hashlib.sha256).hexdigest()


def masked_json(value) -> str:
    return json.dumps(mask(value), allow_nan=False, separators=(",", ":"))


async def init_audit(db, key: str) -> None:
    """Creates the head for a brand-new log only. A missing head is evidence, so keep it so."""
    await db.execute(
        """INSERT INTO audit_head (seq, hash, mac) SELECT 0, $1, $2
           WHERE NOT EXISTS (SELECT 1 FROM audit_log) ON CONFLICT DO NOTHING""",
        GENESIS, sign_head(key, 0, GENESIS))


async def append(conn: asyncpg.Connection, key: str, *, agent_id: str, tool: str, input: str,
                 outcome: str, detail: str | None = None, output: str | None = None,
                 approver: str | None = None, filters: list | None = None, call_id=None, attempts: int = 0, started_at: datetime) -> None:
    """Adds one record. Call it inside the transaction that saves what the record describes.

    input and output must already be masked JSON text.
    """
    # Locks the head until commit: one writer at a time, so two records can never share
    # the same previous record.
    head = await conn.fetchrow("SELECT seq, hash, mac FROM audit_head FOR UPDATE")
    if head is None:
        # Someone deleted it. Carry on after the last record, but unsigned, so that
        # /audit/verify keeps reporting the damage. If two writers get here, one inserts.
        await conn.execute(
            """INSERT INTO audit_head (seq, hash, mac)
               SELECT coalesce(max(seq), 0),
                      coalesce((SELECT hash FROM audit_log ORDER BY seq DESC LIMIT 1), $1),
                      'invalid'
               FROM audit_log ON CONFLICT DO NOTHING""", GENESIS)
        head = await conn.fetchrow("SELECT seq, hash, mac FROM audit_head FOR UPDATE")
    record = {
        "seq": head["seq"] + 1, "call_id": call_id, "request_id": request_id_var.get(),
        "agent_id": agent_id, "tool": tool, "input": input, "outcome": outcome,
        "detail": detail, "approver": approver, "output": output,
        "filters": json.dumps(filters or []), "attempts": attempts, "started_at": started_at,
        "finished_at": datetime.now(timezone.utc), "prev_hash": head["hash"],
    }
    new_hash = record_hash(record)
    if hmac.compare_digest(head["mac"], sign_head(key, head["seq"], head["hash"])):
        mac = sign_head(key, record["seq"], new_hash)
    else:
        # Someone changed the head. Signing it now would hide that, so leave it broken.
        log.error("audit head signature is invalid")
        mac = "invalid"
    await conn.execute(
        """WITH added AS (
               INSERT INTO audit_log (seq, call_id, request_id, agent_id, tool, input, outcome,
                   detail, approver, output, filters, attempts, started_at, finished_at, prev_hash, hash)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16))
           UPDATE audit_head SET seq = $1, hash = $16, mac = $17""",
        *(record[name] for name in HASHED), new_hash, mac)


def _broken(seq: int | None, problem: str, message: str) -> dict:
    return {"status": "broken", "broken_seq": seq, "problem": problem, "message": message}


async def verify_chain(conn: asyncpg.Connection, key: str, last_seq: int = 0,
                       last_hash: str = GENESIS) -> tuple[dict, str]:
    """Walks the log after last_seq. Returns a report with the first problem, and the last hash."""
    async for row in conn.cursor(
            "SELECT * FROM audit_log WHERE seq > $1 ORDER BY seq", last_seq, prefetch=500):
        seq = row["seq"]
        if seq != last_seq + 1:
            return _broken(last_seq + 1, "missing",
                           f"Records {last_seq + 1} to {seq - 1} are missing"), last_hash
        if record_hash(row) != row["hash"]:
            return _broken(seq, "edited", f"Record {seq} was edited"), last_hash
        if row["prev_hash"] != last_hash:
            # This record is intact, so the one before it was edited and given a new hash.
            return _broken(last_seq, "edited", f"Record {last_seq} was edited"), last_hash
        last_seq, last_hash = seq, row["hash"]

    head = await conn.fetchrow("SELECT seq, hash, mac FROM audit_head")
    if head is None or not hmac.compare_digest(
            head["mac"], sign_head(key, head["seq"], head["hash"])):
        return _broken(None, "head_changed",
                       "The signed end of the log was changed or removed"), last_hash
    if last_seq < head["seq"]:
        return _broken(last_seq + 1, "missing", f"The newest records, {last_seq + 1} to "
                       f"{head['seq']}, are missing"), last_hash
    if (last_seq, last_hash) != (head["seq"], head["hash"]):
        return _broken(last_seq, "edited",
                       f"Record {last_seq} does not match the signed end"), last_hash
    return {"status": "ok", "records": last_seq}, last_hash
