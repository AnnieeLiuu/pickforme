"""Autouse network guard for the test suite (Q13 step 2).

Promoted from the investigation probe in `scratch/netguard_probe.py` (see
`docs/plans/2026-12-16-q13-test-external-config-isolation-plan.md`). Application code swallows
connection errors, which is how tests silently reached the production Neon database and real
APIs while staying green. The guard therefore does two things for every outbound attempt:
it blocks the attempt, and it records a violation that fails the test at teardown even when the
code under test catches the exception.

Layers:
- `socket.getaddrinfo`, `socket.socket.connect` / `connect_ex`: catch-all for any Python client
  (requests/urllib3, google-cloud, ...).
- `httpx.Client.send` / `AsyncClient.send`: blocked only when the request would go through a real
  network transport, so in-process ASGI/WSGI clients (FastAPI `TestClient`, `ASGITransport`) work.
- `psycopg` connect and `psycopg_pool.AsyncConnectionPool.open` / `.connection`: psycopg connects
  through libpq (C), which bypasses Python's `socket` module, so it must be blocked at this layer.
- The global `src.db.connection.db_pool` is replaced by a stub whose connections fail and count as
  violations, so tests must mock repositories explicitly instead of relying on a dead database.

Allowed: loopback connections made inside `socket.socketpair()` only. asyncio creates its internal
self-pipe with `socketpair()`, which on Windows is implemented in Python as a connect to
127.0.0.1. Other loopback ports (IDE bridge on :8000, Ollama on :11434) stay blocked.
"""

from __future__ import annotations

import socket
import threading
import traceback
from dataclasses import dataclass, field
from typing import Any

import httpx
import psycopg
import psycopg_pool
import pytest


class NetworkAccessBlocked(ConnectionError):
    """Raised when a test tries to reach the network."""


class DatabaseAccessBlocked(psycopg.OperationalError):
    """Raised when a test tries to open a database connection (subclass keeps realistic error paths)."""


@dataclass
class Violation:
    kind: str
    target: str
    stack: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        where = "\n      ".join(self.stack) or "(no src/ or tests/ frame)"
        return f"{self.kind} -> {self.target}\n      {where}"


def _project_stack() -> list[str]:
    # lookup_lines=False: looking up source lines here triggers pytest's assertion-rewrite
    # "AST constructor recursion depth mismatch" error (seen during the Q13 investigation).
    summary = traceback.StackSummary.extract(traceback.walk_stack(None), lookup_lines=False)
    frames = []
    for frame in reversed(summary):
        path = frame.filename.replace("\\", "/")
        if path.endswith("/tests/network_guard.py"):
            continue
        for marker in ("/src/", "/tests/"):
            index = path.rfind(marker)
            if index != -1:
                frames.append(f"{path[index + 1 :]}:{frame.lineno} in {frame.name}")
                break
    return frames[-8:]


class _BlockedConnection:
    def __init__(self, guard: NetworkGuard, target: str) -> None:
        self._guard = guard
        self._target = target

    async def __aenter__(self) -> Any:
        self._guard.block("db", self._target, DatabaseAccessBlocked)

    async def __aexit__(self, *exc_info: Any) -> bool:
        return False


class _BlockedDbPool:
    """Stand-in for `src.db.connection.db_pool`: `get_db_pool()` returns it whenever it is not None,
    which covers every caller that imported `get_db_pool` by name."""

    def __init__(self, guard: NetworkGuard) -> None:
        self._guard = guard

    def connection(self, *args: Any, **kwargs: Any) -> _BlockedConnection:
        return _BlockedConnection(self._guard, "src.db.connection.db_pool")

    async def open(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def close(self, *args: Any, **kwargs: Any) -> None:
        return None


class NetworkGuard:
    def __init__(self) -> None:
        self.violations: list[Violation] = []
        self._local = threading.local()

    def block(self, kind: str, target: str, exc_type: type[Exception] = NetworkAccessBlocked) -> Any:
        self.violations.append(Violation(kind=kind, target=target, stack=_project_stack()))
        raise exc_type(f"tests/network_guard.py blocked {kind} access to {target}")

    def _in_socketpair(self) -> bool:
        return bool(getattr(self._local, "in_socketpair", False))

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        guard = self

        original_socketpair = socket.socketpair

        def socketpair(*args: Any, **kwargs: Any) -> Any:
            guard._local.in_socketpair = True
            try:
                return original_socketpair(*args, **kwargs)
            finally:
                guard._local.in_socketpair = False

        original_connect = socket.socket.connect
        original_connect_ex = socket.socket.connect_ex

        def connect(sock: socket.socket, address: Any) -> Any:
            if guard._in_socketpair():
                return original_connect(sock, address)
            return guard.block("socket", repr(address))

        def connect_ex(sock: socket.socket, address: Any) -> Any:
            if guard._in_socketpair():
                return original_connect_ex(sock, address)
            return guard.block("socket", repr(address))

        def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
            return guard.block("dns", str(host))

        monkeypatch.setattr(socket, "socketpair", socketpair)
        monkeypatch.setattr(socket.socket, "connect", connect)
        monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
        monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)

        original_async_send = httpx.AsyncClient.send
        original_send = httpx.Client.send

        def _uses_network(client: Any, request: httpx.Request) -> bool:
            try:
                transport = client._transport_for_url(request.url)
            except Exception:
                return True
            return isinstance(transport, (httpx.HTTPTransport, httpx.AsyncHTTPTransport))

        async def async_send(client: httpx.AsyncClient, request: httpx.Request, *args: Any, **kwargs: Any) -> Any:
            if _uses_network(client, request):
                guard.block("http", f"{request.method} {request.url.host}{request.url.path}")
            return await original_async_send(client, request, *args, **kwargs)

        def send(client: httpx.Client, request: httpx.Request, *args: Any, **kwargs: Any) -> Any:
            if _uses_network(client, request):
                guard.block("http", f"{request.method} {request.url.host}{request.url.path}")
            return original_send(client, request, *args, **kwargs)

        monkeypatch.setattr(httpx.AsyncClient, "send", async_send)
        monkeypatch.setattr(httpx.Client, "send", send)

        def _conninfo_host(conninfo: Any) -> str:
            try:
                return str(psycopg.conninfo.conninfo_to_dict(conninfo or "").get("host", "?"))
            except Exception:
                return "?"

        async def async_connect(cls: Any, conninfo: str = "", *args: Any, **kwargs: Any) -> Any:
            return guard.block("db", _conninfo_host(conninfo), DatabaseAccessBlocked)

        def sync_connect(cls: Any, conninfo: str = "", *args: Any, **kwargs: Any) -> Any:
            return guard.block("db", _conninfo_host(conninfo), DatabaseAccessBlocked)

        async def pool_open(pool: Any, *args: Any, **kwargs: Any) -> Any:
            return guard.block("db-pool", _conninfo_host(getattr(pool, "conninfo", "")), DatabaseAccessBlocked)

        def pool_connection(pool: Any, *args: Any, **kwargs: Any) -> Any:
            return _BlockedConnection(guard, _conninfo_host(getattr(pool, "conninfo", "")))

        monkeypatch.setattr(psycopg.AsyncConnection, "connect", classmethod(async_connect))
        monkeypatch.setattr(psycopg.Connection, "connect", classmethod(sync_connect))
        monkeypatch.setattr(psycopg_pool.AsyncConnectionPool, "open", pool_open)
        monkeypatch.setattr(psycopg_pool.AsyncConnectionPool, "connection", pool_connection)

        monkeypatch.setattr("src.db.connection.db_pool", _BlockedDbPool(guard))

    def report(self) -> str:
        lines = [f"Test attempted {len(self.violations)} blocked network/database access(es):"]
        lines += [f"  - {v}" for v in self.violations]
        lines.append("Mock the client or repository in the test (see docs/ARCHITECTURE.md, test settings isolation).")
        return "\n".join(lines)
