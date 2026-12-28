"""Runs a real gateway and real stub tools as separate processes, with a fresh database.

Real processes let the tests kill the gateway partway through a call.
"""
import asyncio
import os
import subprocess
import sys
import time
import uuid

import asyncpg
import httpx
import pytest

ADMIN_URL = os.environ["ADMIN_DATABASE_URL"]
# Each parallel test worker (gw0, gw1, ...) gets its own database and ports.
WORKER = int(os.environ.get("PYTEST_XDIST_WORKER", "gw0").removeprefix("gw"))
TEST_DB = f"gateway_test_{WORKER}"
TEST_URL = ADMIN_URL.rsplit("/", 1)[0] + "/" + TEST_DB
GATEWAY_URL = f"http://127.0.0.1:{8100 + WORKER}"
STUBS_URL = f"http://127.0.0.1:{9100 + WORKER}"
ADMIN_TOKEN = "test-admin-token"
ADMIN = {"X-Admin-Token": ADMIN_TOKEN}


class Service:
    def __init__(self, app: str, url: str, ready_path: str, log_path, env=None):
        self.app, self.url, self.ready_path = app, url, ready_path
        self.log_path, self.env = log_path, env or {}
        self.process = None

    def start(self, **env):
        with open(self.log_path, "ab") as out:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", self.app, "--host", "127.0.0.1",
                 "--port", self.url.rsplit(":", 1)[1], "--no-access-log"],
                env={**os.environ, **self.env, **env}, stdout=out, stderr=subprocess.STDOUT,
            )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                break
            try:
                if httpx.get(self.url + self.ready_path).status_code == 200:
                    return
            except httpx.TransportError:
                pass
            time.sleep(0.05)
        self.kill()
        raise RuntimeError(f"{self.app} did not start:\n{self.logs()}")

    def kill(self):
        """SIGKILL: no cleanup code runs, like a real crash."""
        if self.process and self.process.poll() is None:
            self.process.kill()
            self.process.wait()

    def logs(self) -> str:
        return self.log_path.read_text()


async def _recreate_database():
    conn = await asyncpg.connect(ADMIN_URL)
    try:
        await conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        await conn.execute(f"CREATE DATABASE {TEST_DB}")
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def stubs_service(tmp_path_factory):
    service = Service("stubs.main:app", STUBS_URL, "/_stats/echo",
                      tmp_path_factory.mktemp("logs") / "stubs.log")
    service.start()
    yield service
    service.kill()


@pytest.fixture
def stubs(stubs_service):
    """HTTP client for the stub tools, reset before each test."""
    with httpx.Client(base_url=STUBS_URL, timeout=30) as client:
        client.post("/_reset").raise_for_status()
        yield client


@pytest.fixture
def gateway(tmp_path, stubs):
    """A fresh gateway on an empty database. Tests may kill() and start() it."""
    asyncio.run(_recreate_database())
    service = Service("gateway.main:app", GATEWAY_URL, "/health",
                      tmp_path / "gateway.log", {"DATABASE_URL": TEST_URL, "ADMIN_TOKEN": ADMIN_TOKEN,
                       "AUDIT_HMAC_KEY": "test-audit-key",
                       "CREDENTIAL_KEY": "ZGV2LW9ubHktY3JlZGVudGlhbC1rZXktMzItYnl0ZXM="})
    service.start()
    yield service
    service.kill()


@pytest.fixture
def api(gateway):
    """HTTP client for the gateway."""
    with httpx.Client(base_url=GATEWAY_URL, timeout=30) as client:
        yield client


@pytest.fixture
def register(api):
    """Registers a stub tool: register("echo") or register("slow", timeout_ms=300)."""
    def _register(name, stub=None, **settings):
        spec = {"url": f"{STUBS_URL}/{stub or name}", "input_schema": {"type": "object"},
                "retry_safe": True, "risk_level": "read", "default_allowed": True, **settings}
        spec = {k: v for k, v in spec.items() if v is not None}  # None: leave it out
        response = api.put(f"/admin/tools/{name}", json=spec, headers=ADMIN)
        assert response.status_code in (200, 201), response.text
        return response
    return _register


@pytest.fixture
def sql(gateway):
    """Runs SQL directly in the gateway's database, bypassing the gateway."""
    async def run(query, *args):
        conn = await asyncpg.connect(TEST_URL)
        try:
            return await conn.fetch(query, *args)
        finally:
            await conn.close()
    return lambda query, *args: asyncio.run(run(query, *args))


@pytest.fixture
def call(api):
    """Makes a call as an agent: call("echo", {"a": 1}). Uses a new key unless given one."""
    def _call(tool, input=None, agent="agent-1", key=None):
        return api.post("/calls", json={"tool": tool, "input": input or {}},
                        headers={"X-Agent-ID": agent,
                                 "Idempotency-Key": key or uuid.uuid4().hex})
    return _call
