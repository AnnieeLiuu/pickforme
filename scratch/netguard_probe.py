"""Q13 investigation probe (scratch, see docs/plans/2026-12-16-q13-test-external-config-isolation-plan.md).

Usage (blocks and records every outbound network / DB attempt; nothing leaves the machine):
    NETGUARD_OUT=netguard.json PYTHONPATH=scratch python -m pytest -p netguard_probe -q --tb=line

Promote to an autouse guard in tests/ in Q13 step 2, then delete this file (Scratch SOP).
Notes: stack capture uses lookup_lines=False (source lookups trigger a pytest assertion-rewrite
AST recursion error); loopback must be allowed for asyncio's internal socketpair on Windows.
"""
import json
import os
import socket
import traceback

import pytest

RECORDS: list[dict] = []
CURRENT = {"nodeid": "<collection>"}
OUT = os.environ.get("NETGUARD_OUT", "netguard.json")


def _stack():
    summary = traceback.StackSummary.extract(traceback.walk_stack(None), lookup_lines=False)
    summary.reverse()
    frames = [f for f in summary if ("\\src\\" in f.filename or "/src/" in f.filename or "\\tests\\" in f.filename)]
    return [f"{os.path.basename(f.filename)}:{f.lineno}:{f.name}" for f in frames[-6:]]


def _rec(kind, target):
    RECORDS.append({"test": CURRENT["nodeid"], "kind": kind, "target": str(target), "stack": _stack()})


_orig_gai = socket.getaddrinfo


def _gai(host, *a, **k):
    if host in ("localhost", "127.0.0.1", "::1", None):
        return _orig_gai(host, *a, **k)
    _rec("dns", host)
    raise socket.gaierror(-2, "netguard: blocked")


socket.getaddrinfo = _gai
_orig_connect = socket.socket.connect


def _connect(self, addr):
    if isinstance(addr, tuple) and addr[0] in ("127.0.0.1", "::1", "localhost"):
        return _orig_connect(self, addr)
    _rec("socket", addr)
    raise ConnectionRefusedError("netguard: blocked")


socket.socket.connect = _connect
_orig_cex = socket.socket.connect_ex


def _cex(self, addr):
    if isinstance(addr, tuple) and addr[0] in ("127.0.0.1", "::1", "localhost"):
        return _orig_cex(self, addr)
    _rec("socket", addr)
    return 111


socket.socket.connect_ex = _cex

import httpx  # noqa: E402


_orig_asend = httpx.AsyncClient.send
_orig_send = httpx.Client.send


async def _asend(self, request, *a, **k):
    if request.url.host in ("testserver", "test"):
        return await _orig_asend(self, request, *a, **k)
    _rec("http", f"{request.method} {request.url.host}{request.url.path}")
    raise httpx.ConnectError("netguard: blocked", request=request)


def _send(self, request, *a, **k):
    if request.url.host in ("testserver", "test"):
        return _orig_send(self, request, *a, **k)
    _rec("http", f"{request.method} {request.url.host}{request.url.path}")
    raise httpx.ConnectError("netguard: blocked", request=request)


httpx.AsyncClient.send = _asend
httpx.Client.send = _send

import psycopg  # noqa: E402
import psycopg_pool  # noqa: E402


def _host_of(conninfo):
    try:
        return psycopg.conninfo.conninfo_to_dict(conninfo or "").get("host", "?")
    except Exception:
        return "?"


async def _pool_open(self, *a, **k):
    _rec("db-pool-open", _host_of(getattr(self, "conninfo", "")))


class _Boom:
    async def __aenter__(self):
        raise psycopg.OperationalError("netguard: blocked")

    async def __aexit__(self, *a):
        return False


def _pool_conn(self, *a, **k):
    _rec("db-connection", _host_of(getattr(self, "conninfo", "")))
    return _Boom()


psycopg_pool.AsyncConnectionPool.open = _pool_open
psycopg_pool.AsyncConnectionPool.connection = _pool_conn


async def _aconnect(cls, conninfo="", *a, **k):
    _rec("db-direct", _host_of(conninfo))
    raise psycopg.OperationalError("netguard: blocked")


def _sconnect(cls, conninfo="", *a, **k):
    _rec("db-direct", _host_of(conninfo))
    raise psycopg.OperationalError("netguard: blocked")


psycopg.AsyncConnection.connect = classmethod(_aconnect)
psycopg.Connection.connect = classmethod(_sconnect)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    CURRENT["nodeid"] = item.nodeid
    yield
    CURRENT["nodeid"] = "<between>"


def pytest_sessionfinish(session, exitstatus):
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(RECORDS, f, ensure_ascii=False, indent=1)
