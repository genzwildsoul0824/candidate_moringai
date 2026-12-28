import asyncio
from contextlib import asynccontextmanager

import asyncpg
import httpx
from cryptography.fernet import Fernet
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from gateway import approvals, audit, audit_api, calls, credentials, policy, recovery, registry
from gateway.config import load_settings
from gateway.db import connect
from gateway.errors import install_error_handlers
from gateway.limits import BodyLimitMiddleware
from gateway.logs import RequestIdMiddleware, log, setup_logging

settings = load_settings()
setup_logging(settings.log_level)


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.settings = settings
    app.state.cipher = Fernet(settings.credential_key)
    instance_lock = await recovery.become_only_instance(
        settings.database_url, settings.instance_wait_ms)
    app.state.db = await connect(settings.database_url, settings.db_pool_size)
    await audit.init_audit(app.state.db, settings.audit_hmac_key)
    await recovery.recover_calls(app.state)
    if settings.seed_file:
        await registry.load_seed(app.state.db, settings.seed_file)
    app.state.running = set()
    # Our own timeout covers each attempt. trust_env=False ignores proxy variables.
    # Idle connections are dropped quickly, before the tool closes them under us.
    async with httpx.AsyncClient(
        timeout=None, trust_env=False,
        limits=httpx.Limits(max_connections=None, keepalive_expiry=2),
    ) as client:
        app.state.http = client
        log.info("gateway started")
        background = [asyncio.create_task(approvals.expire_approvals(app.state)),
                      asyncio.create_task(audit_api.check_automatically(app.state))]
        yield
        for task in background:
            task.cancel()
    await app.state.db.close()
    await instance_lock.close()


app = FastAPI(title="Agent Tool Gateway", lifespan=lifespan)
app.add_middleware(BodyLimitMiddleware, max_bytes=settings.max_body_bytes,
                   max_depth=settings.max_json_depth)
app.add_middleware(RequestIdMiddleware)  # added last, so it runs first
install_error_handlers(app)
app.include_router(registry.router)
app.include_router(policy.router)
app.include_router(calls.router)
app.include_router(audit_api.router)
app.include_router(approvals.router)
app.include_router(credentials.router)


@app.get("/health")
async def health(request: Request):
    """200 only when the database answers: without it no call can be served."""
    try:
        async with asyncio.timeout(2):  # includes the wait for a free connection
            await request.app.state.db.fetchval("SELECT 1")
    except (OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError):
        log.exception("health check failed")
        return JSONResponse({"status": "unavailable", "database": "down"}, status_code=503)
    return {"status": "ok", "database": "ok"}
