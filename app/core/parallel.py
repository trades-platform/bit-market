"""Shared forkserver process-pool primitive for CPU-bound fan-out.

Used by both the screening service and the scheduler scan jobs. The per-code
compute (screeners, ``compute_ma_proximity`` / ``compute_trend_streak``) is
pure-Python and GIL-bound, so neither asyncio nor threads parallelise it
(measured for screening: threads are slower than serial) — only a process pool
uses the box's cores.

``forkserver`` (not ``fork``) avoids deadlocking the multi-threaded async
server/scheduler: a plain ``fork`` can inherit a lock held by another thread and
deadlock (Python 3.12 also warns about it). ``forkserver`` forks workers from a
clean, single-threaded server process. Do **not** ``set_forkserver_preload`` the
heavy deps (pandas / core-ti): importing them in the forkserver starts their
thread pools, making it multi-threaded and reintroducing the fork deadlock —
workers import their deps lazily instead, so keep worker functions in a thin
module (see ``app/services/scheduler/jobs/_workers.py``). The pool is a lazily
created, reused module-level singleton shared by every caller in the process.

A worker that dies hard (segfault, OOM-kill, external SIGKILL) puts the pool in a
``BrokenProcessPool`` state; :func:`map_shards` detects that, drops the pool, and
retries once, so a single bad input cannot permanently poison the pool for the
rest of the run (or the next run) — bare ``pool.map`` would otherwise raise on
every subsequent call until the process is restarted.
"""

from __future__ import annotations

import os
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from multiprocessing import get_context
from typing import Any, Callable

#: Upper bound on workers when auto (``0``).
_MAX_AUTO_WORKERS = 8
#: ``forkserver`` avoids deadlocking the multi-threaded async scheduler (a plain
#: ``fork`` can inherit a lock held by another thread) while still amortizing
#: heavy imports across workers (unlike ``spawn``).
_START_METHOD = "forkserver"

_POOL: ProcessPoolExecutor | None = None
_POOL_WORKERS = 0


def auto_workers(configured: int) -> int:
    """Resolve the worker count (``0`` = auto: ``min(cpu, 8)``)."""
    if configured and configured > 0:
        return configured
    cpu = os.cpu_count() or 1
    return max(1, min(cpu, _MAX_AUTO_WORKERS))


def get_pool(max_workers: int) -> ProcessPoolExecutor:
    """Return the shared forkserver pool, (re)creating it if size changed."""
    global _POOL, _POOL_WORKERS
    if _POOL is None or _POOL_WORKERS != max_workers:
        if _POOL is not None:
            _POOL.shutdown(wait=False)
        _POOL = ProcessPoolExecutor(
            max_workers=max_workers, mp_context=get_context(_START_METHOD)
        )
        _POOL_WORKERS = max_workers
    return _POOL


def shutdown_pool() -> None:
    """Tear down the pool (app shutdown, tests, or after a broken-pool failure)."""
    global _POOL, _POOL_WORKERS
    if _POOL is not None:
        _POOL.shutdown(wait=False)
        _POOL = None
        _POOL_WORKERS = 0


def map_shards(
    items: list[Any],
    worker_fn: Callable[[list[Any]], list[Any]],
    max_workers: int,
) -> list[Any]:
    """Run ``worker_fn`` over contiguous shards of ``items``; flatten in order.

    ``worker_fn`` takes a list of items and returns a list of results; results
    are concatenated in input order (contiguous, not round-robin, sharding).
    Runs inline (one call, no pool) when parallelism would not pay:
    ``max_workers <= 1`` or fewer items than workers. On a hard worker death
    (``BrokenProcessPool``) the pool is dropped and the batch retried once on a
    fresh pool; a second failure re-raises but still leaves the pool healthy for
    the next run. Blocking — call via ``asyncio.to_thread``.
    """
    if max_workers <= 1 or len(items) < max_workers:
        return worker_fn(items)
    shards = _contiguous_shards(items, max_workers)
    try:
        return _dispatch(worker_fn, shards, max_workers)
    except BrokenProcessPool:
        shutdown_pool()  # drop the broken pool; rebuilt by the retry below
    try:
        return _dispatch(worker_fn, shards, max_workers)
    except BrokenProcessPool:
        # Genuinely unrecoverable (the input keeps killing workers): fail this
        # job, but leave the pool healthy so the next run isn't poisoned.
        shutdown_pool()
        raise


def _contiguous_shards(items: list[Any], n: int) -> list[list[Any]]:
    """Split ``items`` into at most ``n`` contiguous shards (order-preserving)."""
    size = -(-len(items) // n)  # ceil division
    shards = [items[i : i + size] for i in range(0, len(items), size)]
    return [s for s in shards if s]


def _dispatch(
    worker_fn: Callable[[list[Any]], list[Any]], shards: list[list[Any]], max_workers: int
) -> list[Any]:
    pool = get_pool(max_workers)
    out: list[Any] = []
    for part in pool.map(worker_fn, shards):
        out.extend(part)
    return out
