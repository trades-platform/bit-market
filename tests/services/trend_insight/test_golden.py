"""Golden snapshot of d1_default labels and prompts on a stored index-like series (§6.6).

Regenerate with ``uv run python tests/fixtures/trend_insight/generate.py`` only for an intended
output change (a changed 口径 also needs a new profile name).
"""

from __future__ import annotations

import json

import pytest

from app.services.trend_insight import Subject, bars_from_kline, compute, label, make_brief, resolve_profile
from tests.services.trend_insight.helpers import FIXTURES, load_bars

GOLDEN = json.loads((FIXTURES / "golden.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def frame():
    return compute(bars_from_kline(load_bars()), resolve_profile("d1_default"))


@pytest.mark.parametrize("at", list(GOLDEN))
def test_golden(frame, at):
    labels = label(frame, int(at))
    assert labels.to_jsonable() == GOLDEN[at]["labels"]
    assert make_brief(frame, labels, subject=Subject("000300", "沪深300"), at=int(at)).to_prompt() \
        == GOLDEN[at]["prompt"]


def test_golden_covers_the_label_space():
    seen = {k: {g["labels"][k] for g in GOLDEN.values()} for k in ("direction", "strength", "divergence")}
    assert {"up", "down", "short_up_long_down", "short_down_long_up"} <= seen["direction"]
    assert {"strong", "normal", "weak"} <= seen["strength"]
    assert "bullish" in seen["divergence"]
    rows = [g["labels"] for g in GOLDEN.values()]
    assert any(r["direction_changed"] and r["short_flipped"] for r in rows)
    # a direction change carried by the long slope alone: the short regime keeps counting
    assert any(r["direction_changed"] and not r["short_flipped"] and r["regime_bars"] > 1 for r in rows)
    # a short regime restarting at its first value is not a direction change
    assert any(r["regime_bars"] == 1 and not r["direction_changed"] and r["direction"] == "unknown"
               for r in rows)


def test_bars_fixture_bytes_are_reproducible(tmp_path, monkeypatch):
    import importlib.util
    import time

    spec = importlib.util.spec_from_file_location("ti_generate", FIXTURES / "generate.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    df = load_bars()
    gen.write_bars(df, tmp_path / "a.gz")
    monkeypatch.setattr(time, "time", lambda: 2_000_000_000.0)
    gen.write_bars(df, tmp_path / "b.gz")
    assert (tmp_path / "a.gz").read_bytes() == (tmp_path / "b.gz").read_bytes()
