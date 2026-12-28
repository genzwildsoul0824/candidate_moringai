"""Runs a real gateway and real stub tools as separate processes, with a fresh database.

Real processes let the tests kill the gateway partway through a call.
"""
import asyncio
import os
import subprocess
import sys
import time

import asyncpg
import httpx
import pytest

ADMIN_URL = os.environ["ADMIN_DATABASE_URL"]
TEST_DB = "gateway_test"
TEST_URL = ADMIN_URL.rsplit("/", 1)[0] + "/" + TEST_DB
GATEWAY_URL = "http://127.0.0.1:8100"
STUBS_URL = "http://127.0.0.1:9100"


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
                      tmp_path / "gateway.log", {"DATABASE_URL": TEST_URL})
    service.start()
    yield service
    service.kill()


@pytest.fixture
def api(gateway):
    """HTTP client for the gateway."""
    with httpx.Client(base_url=GATEWAY_URL, timeout=30) as client:
        yield client
