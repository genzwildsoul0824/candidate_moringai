from contextlib import asynccontextmanager

import asyncpg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from gateway.config import load_settings
from gateway.logs import RequestIdMiddleware, log, setup_logging

settings = load_settings()
setup_logging(settings.log_level)


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.db = await asyncpg.create_pool(
        settings.database_url, min_size=1, max_size=settings.db_pool_size
    )
    log.info("gateway started")
    yield
    await app.state.db.close()


app = FastAPI(title="Agent Tool Gateway", lifespan=lifespan)
app.add_middleware(RequestIdMiddleware)


@app.get("/health")
async def health(request: Request):
    """200 only when the database answers: without it no call can be served."""
    try:
        await request.app.state.db.fetchval("SELECT 1", timeout=2)
    except (OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError):
        log.exception("health check failed")
        return JSONResponse({"status": "unavailable", "database": "down"}, status_code=503)
    return {"status": "ok", "database": "ok"}
