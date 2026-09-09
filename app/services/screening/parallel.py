"""Process-pool execution of screening batch jobs across CPU cores.

The per-code screener compute is pure-Python and GIL-bound: neither asyncio nor
threads parallelize it (measured: threads are *slower* than serial). A process
pool is the only way to use the box's cores. We fan out by sharding the
instrument universe round-robin: each worker evaluates *every* job over its slice
of codes, then the parent concatenates the partial results and applies the
cross-sectional normalization over the full set. Each frame is pickled to exactly
one worker, so the data transfer is ~one copy of the universe regardless of how
many jobs share a frequency.

A ``fork`` context is *not* used: forking the multi-threaded asyncio server can
deadlock (a child inheriting a lock held by another thread), and Python 3.12
warns about exactly this. Instead a ``forkserver`` context forks workers from a
clean, single-threaded server process; that server imports pandas / core-ti / the
screener registry once, so each worker fork is cheap and inherits them. The pool
is a lazily-created, reused module-level singleton.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd

from app.core.parallel import get_pool
from app.services.screening.registry import registry
from app.services.screening.screener import ScreenContext

#: ``(index -> (results, skipped, evaluated))`` returned by a shard.
ShardOutcome = dict[int, tuple[list, list[str], int]]


@dataclass(frozen=True)
class ShardJob:
    """Picklable description of one batch job for a worker process."""

    index: int
    screener_name: str
    params: dict[str, Any]
    multi: bool
    frequencies: tuple[str, ...]
    #: Warm-up threshold per frequency. Frequency-keyed because the same bar
    #: count means a different span of history per frequency (see
    #: ``app.services.indicators.min_bars_for``).
    min_bars_by_freq: dict[str, int]


# The forkserver pool, worker-count resolution, and shutdown live in
# :mod:`app.core.parallel` (shared with the scheduler scan jobs). This module
# keeps only the screening-specific shard/evaluate logic and calls back into
# ``get_pool`` to dispatch.


def evaluate_shard(
    jobs: list[ShardJob],
    data_by_freq: dict[str, dict[str, pd.DataFrame]],
    screen_codes: list[str],
    name_by_code: dict[str, str],
    context: ScreenContext | None = None,
) -> ShardOutcome:
    """Evaluate every job over one shard's frames (runs inline or in a worker).

    Pre-warms shared indicator columns once, then evaluates each job. Returns raw
    ``(results, skipped, evaluated)`` per job index; the parent sorts, merges and
    normalizes over the full universe.
    """
    # Imported lazily so this module has no import-time dependency on the service
    # (which imports this module) and so fork/spawn workers resolve them fresh.
    from app.services.screening.service import (
        _eval_multi,
        _eval_single,
        _prewarm_frames,
    )

    _prewarm_frames(jobs, data_by_freq)
    out: ShardOutcome = {}
    for job in jobs:
        screener = registry.get(job.screener_name)
        parsed = screener.params_model(**job.params)
        if job.multi:
            out[job.index] = _eval_multi(
                screener,
                parsed,
                job.min_bars_by_freq,
                list(job.frequencies),
                data_by_freq,
                screen_codes,
                name_by_code,
            )
        else:
            freq = job.frequencies[0]
            out[job.index] = _eval_single(
                screener,
                parsed,
                freq,
                job.min_bars_by_freq[freq],
                data_by_freq[freq],
                name_by_code,
                context,
            )
    return out


def _shard_codes(codes: list[str], n: int) -> list[list[str]]:
    """Round-robin partition ``codes`` into ``n`` balanced shards (drops empties)."""
    if n <= 1:
        return [codes]
    shards = [codes[i::n] for i in range(n)]
    return [s for s in shards if s]


def run_parallel(
    jobs: list[ShardJob],
    data_by_freq: dict[str, dict[str, pd.DataFrame]],
    screen_codes: list[str],
    name_by_code: dict[str, str],
    max_workers: int,
    context: ScreenContext | None = None,
) -> ShardOutcome:
    """Evaluate all jobs across the process pool, sharding the code universe.

    Synchronous and blocking; call via ``asyncio.to_thread`` so the event loop
    stays free. Each shard carries only its own codes' frames, so the total
    pickled payload is ~one copy of the universe.
    """
    shards = _shard_codes(screen_codes, max_workers)
    if len(shards) <= 1:
        return evaluate_shard(jobs, data_by_freq, screen_codes, name_by_code, context)

    pool = get_pool(max_workers)
    futures = []
    for shard in shards:
        shard_set = set(shard)
        shard_data = {
            freq: {c: frames[c] for c in shard_set if c in frames}
            for freq, frames in data_by_freq.items()
        }
        shard_names = {c: name_by_code.get(c, c) for c in shard}
        futures.append(
            pool.submit(evaluate_shard, jobs, shard_data, shard, shard_names, context)
        )

    merged: ShardOutcome = {}
    for future in futures:
        for index, (results, skipped, evaluated) in future.result().items():
            if index not in merged:
                merged[index] = ([], [], 0)
            acc_results, acc_skipped, acc_evaluated = merged[index]
            acc_results.extend(results)
            acc_skipped.extend(skipped)
            merged[index] = (acc_results, acc_skipped, acc_evaluated + evaluated)
    return merged
