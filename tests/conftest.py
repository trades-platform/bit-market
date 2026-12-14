"""Pytest configuration.

Isolate the test database from the development database. The application's
async engine is created at import time from ``DATABASE_URL``, and the screening
seed fixtures wipe the instrument/group tables, so tests MUST NOT run against
``data/bit-market.db``. Point them at a dedicated, disposable test database
before any application module is imported.

Two further isolations are set up here, both before any application module
loads: outbound network is refused, and password hashing is made cheap. Each is
explained at its own definition below.
"""

import os
import socket
from pathlib import Path

import bcrypt
import pytest

# Each parallel worker gets its own database file. The fixtures below delete
# whole tables to reach a known state, so workers sharing one file would wipe
# each other's rows mid-test. Empty suffix when running single-process.
_WORKER = os.environ.get("PYTEST_XDIST_WORKER", "")
_TEST_DB_PATH = Path(f"data/test{('-' + _WORKER) if _WORKER else ''}.db")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///./{_TEST_DB_PATH.as_posix()}"

# Keep the K-line disk cache out of the test working tree: default-constructed
# services (e.g. a bare ScreeningService) build the cache from settings, which
# would otherwise create data/kline-cache-*.db. Tests that need the cache inject
# their own instance against a tmp path.
os.environ.setdefault("KLINE_CACHE_ENABLED", "false")

# The tickflow admission window is shared across processes through a SQLite file;
# give each worker its own so parallel workers neither share nor block one another.
_RATE_LIMIT_DB_PATH = Path(f"data/test-rate-limit{('-' + _WORKER) if _WORKER else ''}.db")
os.environ["RATE_LIMIT_DB_PATH"] = _RATE_LIMIT_DB_PATH.as_posix()
for _suffix in ("", "-wal", "-shm"):
    Path(f"{_RATE_LIMIT_DB_PATH}{_suffix}").unlink(missing_ok=True)

# Isolate the dedicated analytics SQLite database per xdist worker as well.
_ANALYTICS_DB_PATH = Path(f"data/test-analytics{('-' + _WORKER) if _WORKER else ''}.db")
os.environ["ANALYTICS_DATABASE_URL"] = f"sqlite+aiosqlite:///./{_ANALYTICS_DB_PATH.as_posix()}"
for _suffix in ("", "-wal", "-shm", ".migrate.lock"):
    Path(f"{_ANALYTICS_DB_PATH}{_suffix}").unlink(missing_ok=True)

# Start each test session from a clean database file.
_TEST_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
if _TEST_DB_PATH.exists():
    _TEST_DB_PATH.unlink()


# --- No outbound network -----------------------------------------------------
#
# Tests reached live market-data hosts, one of them opening 165 connections in a
# single test, because a fixture that should stub the fetch did not. Nothing was
# asserted about the result: with the network blocked every test still passes and
# the same endpoint returns identical bars from a local source.
#
# So the fetch bought nothing while costing seconds, making the run depend on a
# third party, and spending the tickflow budget -- a hard 120 requests/minute
# shared with production. This raises rather than warns for exactly that reason:
# a live fetch that changes no assertion is invisible, and a warning is what the
# suite already emitted and nobody read. A failure is the only signal that
# arrives.
#
# Loopback and unix sockets stay open: TestClient and the multiprocessing tests
# need them.
class OutboundNetworkBlocked(RuntimeError):
    """A test tried to reach the network. Stub the fetch instead."""


_real_create_connection = socket.create_connection
_real_socket_connect = socket.socket.connect
_real_socket_connect_ex = socket.socket.connect_ex
_real_getaddrinfo = socket.getaddrinfo


def _is_local(host: object) -> bool:
    if isinstance(host, bytes):  # AF_UNIX paths may be bytes
        host = host.decode("utf-8", "replace")
    return isinstance(host, str) and (
        host.startswith(("127.", "/", "\0"))
        or host in ("localhost", "::1", "0.0.0.0")
    )


def _host_of(address: object) -> object:
    return address[0] if isinstance(address, tuple) and address else address


def _guarded_create_connection(address, *args, **kwargs):
    if not _is_local(_host_of(address)):
        raise OutboundNetworkBlocked(f"outbound connection to {address!r}")
    return _real_create_connection(address, *args, **kwargs)


def _guarded_socket_connect(self, address):
    if not _is_local(_host_of(address)):
        raise OutboundNetworkBlocked(f"outbound connection to {address!r}")
    return _real_socket_connect(self, address)


def _guarded_socket_connect_ex(self, address):
    # connect_ex reports failure by returning an errno rather than raising, so
    # guarding only connect() leaves it a way out to the network -- verified:
    # it reached a live host in 107ms while connect() to the same host raised.
    # This raises anyway rather than returning ECONNREFUSED: a caller that
    # swallows the errno would put us back to a silent live fetch, which is the
    # thing being prevented.
    if not _is_local(_host_of(address)):
        raise OutboundNetworkBlocked(f"outbound connection to {address!r}")
    return _real_socket_connect_ex(self, address)


def _guarded_getaddrinfo(host, *args, **kwargs):
    if not _is_local(host):
        raise OutboundNetworkBlocked(f"DNS lookup for {host!r}")
    return _real_getaddrinfo(host, *args, **kwargs)


socket.create_connection = _guarded_create_connection
socket.socket.connect = _guarded_socket_connect
socket.socket.connect_ex = _guarded_socket_connect_ex
socket.getaddrinfo = _guarded_getaddrinfo


# --- Cheap password hashing --------------------------------------------------
#
# bcrypt's cost factor was the single largest item in a full run: the suite hashes
# 68 times and verifies 187 times, and at the library default (cost 12 = 4096
# rounds) each of those 255 calls burns ~185ms -- 47s, over half the runtime.
# That cost is the point of bcrypt in production, where it is what makes a stolen
# hash expensive to attack. It buys a test nothing: no test asserts on it, and
# the hash only needs to round-trip. At the minimum cost the same calls total
# 0.23s.
#
# This lives here rather than as a setting on purpose. A configurable cost factor
# is one environment variable away from silently weakening a real deployment: it
# raises no error, fails no request, logs nothing, and the consequences surface
# only after a breach. Confining it to the test process makes the weak cost
# unreachable from anywhere else.
#
# ``hash_password`` calls ``bcrypt.gensalt()`` with no arguments, so this patches
# the library rather than adding a seam to app/core/security.py, which stays
# untouched -- the real hashing and verification code still runs, and mutating
# either of them still fails the suite. Verification needs no patch: bcrypt reads
# the cost from the stored hash, so hashes made cheaply also verify cheaply.
_real_gensalt = bcrypt.gensalt
_TEST_BCRYPT_ROUNDS = 4  # bcrypt's minimum


def _cheap_gensalt(rounds: int | None = None, prefix: bytes = b"2b") -> bytes:
    """Always the minimum cost, whatever the caller asked for.

    An explicit ``rounds`` is overridden rather than honoured, so a test cannot
    accidentally reintroduce a 185ms hash. Nothing in the suite passes one; if
    something ever needs a specific cost it should call ``_real_gensalt``, which
    is kept here for that purpose.
    """
    return _real_gensalt(rounds=_TEST_BCRYPT_ROUNDS, prefix=prefix)


bcrypt.gensalt = _cheap_gensalt


@pytest.fixture(scope="session", autouse=True)
def _configure_market_data():
    """Configure core-data domain routing for the test session.

    The market/K-line endpoints call core-data's ``get_kline``, which needs a
    backend route per domain. The app sets these up in its ``lifespan``, but the
    tests use a bare ``TestClient(app)`` that never runs ``lifespan``, so the
    routes must be configured here.
    """
    from app.core.config import get_settings
    from app.main import configure_market_data

    configure_market_data(get_settings())
    yield
