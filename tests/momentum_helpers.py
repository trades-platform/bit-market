"""Shared helpers for the momentum strategy-core tests (fixtures and hand-built bars)."""

from __future__ import annotations

import gzip
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "momentum"


def load_fixture(name: str):
    with gzip.open(FIXTURES / name, "rt", encoding="utf-8") as fh:
        return json.load(fh)


def dec(value) -> float:
    """Fixture number: None -> NaN, "inf"/"-inf" -> infinities."""
    if value is None:
        return math.nan
    if value == "inf":
        return math.inf
    if value == "-inf":
        return -math.inf
    return float(value)


def dec_list(values) -> np.ndarray:
    return np.array([dec(v) for v in values], dtype=float)


def frame_from_json(data: dict) -> pd.DataFrame:
    index = pd.DatetimeIndex(pd.to_datetime(data["dates"]))
    return pd.DataFrame({k: dec_list(v) for k, v in data.items() if k != "dates"}, index=index)


def bars(closes, *, start="2024-01-02", opens=None, volume=1e6, index=None) -> pd.DataFrame:
    """Daily bars with explicit closes; high/low bracket open and close (the source's flat_bars)."""
    closes = np.asarray(closes, dtype=float)
    opens = closes if opens is None else np.asarray(opens, dtype=float)
    if index is None:
        index = pd.bdate_range(start, periods=len(closes))
    vol = np.broadcast_to(np.asarray(volume, dtype=float), closes.shape).copy()
    return pd.DataFrame(
        {"open": opens, "high": np.maximum(closes, opens), "low": np.minimum(closes, opens),
         "close": closes, "volume": vol, "amount": vol * closes},
        index=index,
    )


def assert_close(actual: np.ndarray, expected: np.ndarray, rtol: float = 1e-12) -> None:
    actual = np.asarray(actual, dtype=float)
    expected = np.asarray(expected, dtype=float)
    assert actual.shape == expected.shape
    assert np.array_equal(np.isnan(actual), np.isnan(expected)), "NaN positions differ"
    assert np.array_equal(np.isposinf(actual), np.isposinf(expected)), "+inf positions differ"
    assert np.array_equal(np.isneginf(actual), np.isneginf(expected)), "-inf positions differ"
    finite = np.isfinite(expected)
    np.testing.assert_allclose(actual[finite], expected[finite], rtol=rtol, atol=0)


class FixedSignal:
    """A test signal whose ranking score is a given table (index = dates, columns = codes).

    One role, ``primary``: finite values pass, NaN is ``unavailable``. Lets replay tests
    script rankings bar by bar without engineering prices.
    """

    def __init__(self, scores: pd.DataFrame, history: int = 1):
        self._scores = scores
        self._history = history

    @property
    def history(self) -> int:
        return self._history

    @property
    def role_names(self):
        return ("primary",)

    def score(self, panel_bars, excluded=frozenset()):
        from app.services.strategy.momentum.signal import RoleFrames, SignalFrames

        raw = self._scores.reindex(panel_bars.close.index)[list(panel_bars.close.columns)].astype(float)
        passed = raw.notna()
        verdict = pd.DataFrame(np.where(passed, "pass", "unavailable").astype(object), index=raw.index,
                               columns=raw.columns)
        frames = RoleFrames("primary", None, raw, verdict, passed)
        return SignalFrames((frames,), passed, raw.where(passed))


def flat_frames(codes, n, *, price=10.0, start="2024-01-02"):
    """Flat-price bars for ``codes`` (scores come from a FixedSignal)."""
    return {c: bars([price] * n, start=start) for c in codes}


def eff_scenarios() -> list[dict]:
    """The ``eff.json.gz`` engine scenarios in the ``parity.json.gz`` format (shared panels expanded)."""
    data = load_fixture("eff.json.gz")
    panels = data["panels"]
    return [{**sc, "inputs": {c: panels[sc["panel"]][c] for c in sc["config"]["codes"]}} for sc in data["scenarios"]]
