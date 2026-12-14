"""Tests for pure daily-indicator computation, calendars, publication gate,
frame cleaning, bar fingerprints, finality transitions, and job fingerprints.

Covers openspec ``daily-indicator-snapshots`` Tasks 3.1 and 4.1-4.3.
"""

from __future__ import annotations

import json
import math
from dataclasses import fields
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from app.services.indicators_snapshot import (
    CALC_VERSION,
    FINALITY_PROVISIONAL,
    FINALITY_RECONCILED,
    FINALITY_VERIFIED,
    FINALITY_VOLUME_RATIO,
    RECONCILE_GAP_S,
    SETTLE_AT,
    VENUES,
    VERIFY_AT,
    CalendarUnavailableError,
    ComputedIndicatorRow,
    MemberInput,
    StoredFinality,
    TradingCalendar,
    bar_fingerprint,
    classify,
    clean_frame,
    compute_rows,
    due_session,
    is_etf_code,
    is_trading_day,
    job_fingerprint,
    load_calendar,
    next_finality,
    publication_check,
)
from app.services.scheduler.runner import job_fingerprint as runner_job_fingerprint
from app.services.screening.screeners.rsrs_momentum import (
    RsrsMomentumParams,
    RsrsMomentumScreener,
    _has_flat_window,
    has_flat_window,
)
from app.services.strategy.momentum.bars import Bars
from app.services.strategy.momentum.scorers import (
    efficiency_score,
    log_slope_score,
    rsrs_momentum_score,
)

CN_TZ = ZoneInfo("Asia/Shanghai")
SCREENER = RsrsMomentumScreener()


def _make_ohlcv(
    n_bars: int = 200,
    *,
    end_date: date = date(2026, 12, 14),
    seed: int = 7,
    with_amount: bool = True,
    step_days: int = 1,
) -> pd.DataFrame:
    """Build a synthetic strictly positive, non-degenerate daily OHLCV(+amount) frame."""
    rng = np.random.default_rng(seed)
    dates = [end_date - timedelta(days=step_days * (n_bars - 1 - i)) for i in range(n_bars)]
    returns = rng.normal(0.001, 0.015, n_bars)
    close = 20.0 * np.exp(np.cumsum(returns))
    spread_up = rng.uniform(0.005, 0.03, n_bars)
    spread_dn = rng.uniform(0.005, 0.03, n_bars)
    high = close * (1.0 + spread_up)
    low = close * (1.0 - spread_dn)
    open_ = low + (high - low) * rng.uniform(0.15, 0.85, n_bars)
    volume = rng.uniform(1e6, 5e6, n_bars)
    data: dict[str, np.ndarray] = {
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    }
    if with_amount:
        data["amount"] = close * volume
    return pd.DataFrame(data, index=pd.DatetimeIndex(dates))


# ---- Task 3.1: public has_flat_window + private alias -----------------------


def test_has_flat_window_public_and_private_alias():
    assert _has_flat_window is has_flat_window
    vals = np.linspace(10.0, 20.0, 150)
    assert has_flat_window(vals, 20, 40) is False
    assert has_flat_window(vals, 20, 120) is False

    # Non-dyadic constant 20-bar window inside the M=120 span vs one bar before it.
    flat_in = vals.copy()
    flat_in[-139:-119] = 0.1
    assert has_flat_window(flat_in, 20, 120) is True

    flat_before = vals.copy()
    flat_before[-140:-120] = 0.1
    assert has_flat_window(flat_before, 20, 120) is False


# ---- Scorer / screener bit-identicality & no forbidden columns --------------


def test_compute_rows_bit_identical_to_scorers_and_rsrs_screener_on_300_members():
    t_date = date(2026, 12, 14)
    members: list[MemberInput] = []
    frames: dict[tuple[str, str], pd.DataFrame] = {}
    for i in range(300):
        code = f"{600000 + i:06d}.SH"
        df = _make_ohlcv(160 + (i % 80), end_date=t_date, seed=100 + i)
        frames[("cn_stock", code)] = df
        members.append(
            MemberInput(
                type="cn_stock",
                code=code,
                frame=df,
                source="tickflow",
                read_at=datetime(2026, 12, 14, 15, 43, tzinfo=CN_TZ),
            )
        )

    rows = compute_rows(members, t_date)
    assert len(rows) == 300

    # Verify schema carries ONLY the 5 direct strength indicators (no beta/r2/rank).
    row_field_names = {f.name for f in fields(ComputedIndicatorRow)}
    assert {"slope20", "slope26", "eff25", "rsrs_z40", "rsrs_z120"}.issubset(row_field_names)
    for forbidden in ("rsrs_beta", "rsrs_r2", "rank", "composite", "z_score"):
        assert forbidden not in row_field_names

    for key, row in rows.items():
        df = frames[key]
        assert row.is_fresh is True
        assert row.last_bar_date == t_date
        assert row.calc_version == CALC_VERSION
        assert row.close == float(df["close"].iloc[-1])
        assert row.amount_20d_med == float(np.median(df["amount"].iloc[-20:].to_numpy(dtype=float)))

        # Bit-for-bit equality against individual scorer calls on the member's own tail.
        exp_s20 = float(
            log_slope_score(df[["close"]].iloc[-20:], 20, annual=250, weights="quadratic").iloc[-1, 0]
        )
        exp_s26 = float(
            log_slope_score(df[["close"]].iloc[-26:], 26, annual=250, weights="quadratic").iloc[-1, 0]
        )
        tail26 = df.iloc[-26:]
        exp_eff = float(
            efficiency_score(
                Bars(tail26[["open"]], tail26[["high"]], tail26[["low"]], tail26[["close"]]),
                25,
            ).iloc[-1, 0]
        )
        h60, l60 = df[["high"]].iloc[-60:], df[["low"]].iloc[-60:]
        exp_z40 = float(rsrs_momentum_score(Bars(h60, h60, l60, h60), 20, z_window=40).iloc[-1, 0])
        h140, l140 = df[["high"]].iloc[-140:], df[["low"]].iloc[-140:]
        exp_z120 = float(
            rsrs_momentum_score(Bars(h140, h140, l140, h140), 20, z_window=120).iloc[-1, 0]
        )

        # Also bit-identical to RsrsMomentumScreener.
        scr_z40 = SCREENER.evaluate(df, RsrsMomentumParams(n=20, z_window=40), "1d")
        scr_z120 = SCREENER.evaluate(df, RsrsMomentumParams(n=20, z_window=120), "1d")
        assert scr_z40 is not None and scr_z120 is not None

        assert row.slope20 == (0.0 if exp_s20 == 0.0 else exp_s20)
        assert row.slope26 == (0.0 if exp_s26 == 0.0 else exp_s26)
        assert row.eff25 == (0.0 if exp_eff == 0.0 else exp_eff)
        assert row.rsrs_z40 == (0.0 if exp_z40 == 0.0 else exp_z40) == scr_z40.score
        assert row.rsrs_z120 == (0.0 if exp_z120 == 0.0 else exp_z120) == scr_z120.score

        for val in (row.slope20, row.slope26, row.eff25, row.rsrs_z40, row.rsrs_z120):
            assert val is not None and math.isfinite(val)
            if val == 0.0:
                assert math.copysign(1.0, val) == 1.0


# ---- Bar-count boundaries (59 / 60 / 139 / 140) & non-dyadic flat windows ---


def test_bar_count_boundaries_and_non_dyadic_flat_windows_are_null():
    t_date = date(2026, 12, 14)

    # 59 bars: raw rsrs_momentum_score gives a finite value, but snapshot MUST emit NULL.
    df59 = _make_ohlcv(59, end_date=t_date, seed=11)
    h59, l59 = df59[["high"]], df59[["low"]]
    assert np.isfinite(rsrs_momentum_score(Bars(h59, h59, l59, h59), 20, z_window=40).iloc[-1, 0])
    r59 = compute_rows([MemberInput("cn_stock", "600001.SH", df59)], t_date)[("cn_stock", "600001.SH")]
    assert r59.rsrs_z40 is None and r59.rsrs_z120 is None
    assert r59.slope20 is not None and r59.slope26 is not None and r59.eff25 is not None

    # 60 bars: rsrs_z40 populated, rsrs_z120 NULL.
    df60 = _make_ohlcv(60, end_date=t_date, seed=11)
    r60 = compute_rows([MemberInput("cn_stock", "600001.SH", df60)], t_date)[("cn_stock", "600001.SH")]
    assert r60.rsrs_z40 is not None and math.isfinite(r60.rsrs_z40)
    assert r60.rsrs_z120 is None

    # 139 bars: raw rsrs_momentum_score(z_window=120) gives finite, snapshot MUST emit NULL.
    df139 = _make_ohlcv(139, end_date=t_date, seed=12)
    h139, l139 = df139[["high"]], df139[["low"]]
    assert np.isfinite(rsrs_momentum_score(Bars(h139, h139, l139, h139), 20, z_window=120).iloc[-1, 0])
    r139 = compute_rows([MemberInput("cn_stock", "600002.SH", df139)], t_date)[("cn_stock", "600002.SH")]
    assert r139.rsrs_z40 is not None and r139.rsrs_z120 is None

    # 140 bars: both rsrs_z40 and rsrs_z120 populated.
    df140 = _make_ohlcv(140, end_date=t_date, seed=12)
    r140 = compute_rows([MemberInput("cn_stock", "600002.SH", df140)], t_date)[("cn_stock", "600002.SH")]
    assert r140.rsrs_z40 is not None and r140.rsrs_z120 is not None

    # Non-dyadic flat window in high (12.1) and low (0.1): raw scorer gives a spurious
    # finite value at n=20 due to float64 centering residual, yet snapshot MUST emit NULL.
    for col, const_val in (("high", 12.1), ("low", 0.1)):
        df_flat = _make_ohlcv(160, end_date=t_date, seed=13)
        df_flat.iloc[-20:, df_flat.columns.get_loc(col)] = const_val
        if col == "high":
            # Keep low strictly varying and below 12.1 (not clamped to a constant).
            df_flat["low"] = df_flat["low"] * 0.4
        else:
            df_flat["high"] = np.maximum(df_flat["high"], 0.5)
        hf, lf = df_flat[["high"]], df_flat[["low"]]
        assert np.isfinite(rsrs_momentum_score(Bars(hf, hf, lf, hf), 20, z_window=40).iloc[-1, 0])
        rf = compute_rows([MemberInput("cn_stock", "600003.SH", df_flat)], t_date)[
            ("cn_stock", "600003.SH")
        ]
        assert rf.rsrs_z40 is None and rf.rsrs_z120 is None
        assert rf.slope20 is not None


# ---- Per-scorer window degenerate & positive cases --------------------------


def test_per_scorer_window_positive_and_degenerate_cases():
    t_date = date(2026, 12, 14)

    # 1. Fully valid 300-bar tickflow instrument -> all 5 indicators + amount_20d_med finite.
    df_ok = _make_ohlcv(300, end_date=t_date, seed=21)
    r_ok = compute_rows([MemberInput("cn_stock", "600100.SH", df_ok, source="tickflow")], t_date)[
        ("cn_stock", "600100.SH")
    ]
    assert r_ok.bars_count == 300
    for val in (
        r_ok.close,
        r_ok.amount_20d_med,
        r_ok.slope20,
        r_ok.slope26,
        r_ok.eff25,
        r_ok.rsrs_z40,
        r_ok.rsrs_z120,
    ):
        assert val is not None and math.isfinite(val)

    # 2. slope20 vs slope26 window isolation: NaN at bar -21 kills slope26/eff25 but keeps slope20.
    df_nan21 = _make_ohlcv(160, end_date=t_date, seed=22)
    df_nan21.iloc[-21, df_nan21.columns.get_loc("close")] = np.nan
    r_nan21 = compute_rows([MemberInput("cn_stock", "600101.SH", df_nan21)], t_date)[
        ("cn_stock", "600101.SH")
    ]
    assert r_nan21.slope20 is not None and math.isfinite(r_nan21.slope20)
    assert r_nan21.slope26 is None and r_nan21.eff25 is None

    # 3. Constant last 20 closes -> slope20 NULL; non-constant earlier 6 bars keeps slope26 finite.
    df_const20 = _make_ohlcv(160, end_date=t_date, seed=23)
    df_const20.iloc[-20:, df_const20.columns.get_loc("close")] = 15.0
    r_c20 = compute_rows([MemberInput("cn_stock", "600102.SH", df_const20)], t_date)[
        ("cn_stock", "600102.SH")
    ]
    assert r_c20.slope20 is None
    assert r_c20.slope26 is not None and math.isfinite(r_c20.slope26)

    # 4. Constant last 26 closes -> both slope20 and slope26 NULL.
    df_const26 = _make_ohlcv(160, end_date=t_date, seed=24)
    df_const26.iloc[-26:, df_const26.columns.get_loc("close")] = 15.0
    r_c26 = compute_rows([MemberInput("cn_stock", "600103.SH", df_const26)], t_date)[
        ("cn_stock", "600103.SH")
    ]
    assert r_c26.slope20 is None and r_c26.slope26 is None

    # 5. eff25 degenerate: constant center (O+H+L+C)/4 across last 26 bars even with varying OHLC!
    df_const_center = _make_ohlcv(160, end_date=t_date, seed=25)
    delta = np.linspace(0.2, 1.5, 26)
    df_const_center.iloc[-26:, df_const_center.columns.get_loc("open")] = 10.0 - 0.5 * delta
    df_const_center.iloc[-26:, df_const_center.columns.get_loc("high")] = 10.0 + delta
    df_const_center.iloc[-26:, df_const_center.columns.get_loc("low")] = 10.0 - delta
    df_const_center.iloc[-26:, df_const_center.columns.get_loc("close")] = 10.0 + 0.5 * delta
    r_cc = compute_rows([MemberInput("cn_stock", "600104.SH", df_const_center)], t_date)[
        ("cn_stock", "600104.SH")
    ]
    assert r_cc.eff25 is None
    assert r_cc.slope20 is not None and r_cc.slope26 is not None

    # 6. Non-positive open in last 26 -> eff25 NULL while slope20/slope26 stay finite.
    df_bad_open = _make_ohlcv(160, end_date=t_date, seed=26)
    df_bad_open.iloc[-5, df_bad_open.columns.get_loc("open")] = 0.0
    r_bo = compute_rows([MemberInput("cn_stock", "600105.SH", df_bad_open)], t_date)[
        ("cn_stock", "600105.SH")
    ]
    assert r_bo.eff25 is None
    assert r_bo.slope20 is not None and r_bo.slope26 is not None

    # 7. Zero-variance RSRS raw series (exact integer-step line, high = low + 1) -> NULL.
    df_line = _make_ohlcv(160, end_date=t_date, seed=27)
    df_line["low"] = np.arange(10.0, 170.0)
    df_line["high"] = df_line["low"] + 1.0
    r_line = compute_rows([MemberInput("cn_stock", "600106.SH", df_line)], t_date)[
        ("cn_stock", "600106.SH")
    ]
    assert r_line.rsrs_z40 is None and r_line.rsrs_z120 is None

    # 8. Overflowing log_slope (+inf: 250 * 59 / 19 > 709.78) -> emitted as NULL (never +/-inf).
    df_huge = _make_ohlcv(160, end_date=t_date, seed=28)
    df_huge.iloc[-20:, df_huge.columns.get_loc("close")] = np.exp(np.linspace(1.0, 60.0, 20))
    r_huge = compute_rows([MemberInput("cn_stock", "600107.SH", df_huge)], t_date)[
        ("cn_stock", "600107.SH")
    ]
    assert r_huge.slope20 is None

    # 9. Non-positive amount in last 20 -> amount_20d_med NULL.
    df_bad_amt = _make_ohlcv(160, end_date=t_date, seed=29)
    df_bad_amt.iloc[-3, df_bad_amt.columns.get_loc("amount")] = 0.0
    r_ba = compute_rows([MemberInput("cn_stock", "600108.SH", df_bad_amt)], t_date)[
        ("cn_stock", "600108.SH")
    ]
    assert r_ba.amount_20d_med is None


# ---- Batch and chunk-size independence --------------------------------------


def test_compute_rows_independent_of_batch_size_and_chunk_size():
    t_date = date(2026, 12, 14)
    target_df = _make_ohlcv(210, end_date=t_date, seed=777)
    target = MemberInput("cn_stock", "600519.SH", target_df, source="tickflow")

    small_batch = [target] + [
        MemberInput("cn_stock", f"{600001 + i:06d}.SH", _make_ohlcv(170, end_date=t_date, seed=i))
        for i in range(10)
    ]
    large_batch = [
        MemberInput("cn_stock", f"{601000 + i:06d}.SH", _make_ohlcv(150 + (i % 40), end_date=t_date, seed=500 + i))
        for i in range(1000)
    ]
    large_batch.insert(600, target)  # crosses the 512 chunk boundary

    r_small_512 = compute_rows(small_batch, t_date, chunk_size=512)[("cn_stock", "600519.SH")]
    r_large_512 = compute_rows(large_batch, t_date, chunk_size=512)[("cn_stock", "600519.SH")]
    r_large_unbounded = compute_rows(large_batch, t_date, chunk_size=2000)[("cn_stock", "600519.SH")]
    r_solo = compute_rows([target], t_date, chunk_size=1)[("cn_stock", "600519.SH")]

    assert r_small_512 == r_large_512 == r_large_unbounded == r_solo


# ---- Frame cleaning, gapped, classify, amount normalization, same-code types


def test_clean_frame_validation_sorting_dedup_and_gapped():
    t_date = date(2026, 12, 14)
    base = _make_ohlcv(30, end_date=t_date, seed=31)

    # Reject empty / None / duplicate columns / missing columns / > 1000 rows / numeric index.
    assert clean_frame(None).valid is False
    assert clean_frame(base.iloc[0:0]).valid is False
    assert clean_frame(pd.concat([base, base[["close"]]], axis=1)).valid is False
    assert clean_frame(base.drop(columns=["low"])).valid is False
    assert clean_frame(_make_ohlcv(1001, end_date=t_date, seed=32)).valid is False
    assert clean_frame(_make_ohlcv(1000, end_date=t_date, seed=32)).valid is True
    assert clean_frame(base.reset_index(drop=True)).valid is False

    # Reject disallowed dtypes: bool, complex, datetime, timedelta, non-numeric object, 10**400.
    bad_bool = base.copy()
    bad_bool["close"] = True
    assert clean_frame(bad_bool).valid is False

    bad_complex = base.copy()
    bad_complex["high"] = base["high"].to_numpy() + 1j
    assert clean_frame(bad_complex).valid is False

    bad_dt = base.copy()
    bad_dt["low"] = pd.date_range("2026-01-01", periods=len(base))
    assert clean_frame(bad_dt).valid is False

    bad_td = base.copy()
    bad_td["volume"] = pd.to_timedelta(np.arange(len(base)), unit="D")
    assert clean_frame(bad_td).valid is False

    for bad_obj in ("abc", True, 1 + 2j, 10**400):
        df_obj = base.astype({"open": object})
        df_obj.iloc[-1, df_obj.columns.get_loc("open")] = bad_obj
        assert clean_frame(df_obj).valid is False

    # Unordered dates + duplicate date (keep last!) + invalid date dropped.
    shuffled = pd.concat([base.iloc[[5, 2, 0]], base.iloc[[5]]], axis=0)
    shuffled.iloc[-1, shuffled.columns.get_loc("close")] = 999.25
    with_bad_idx = pd.concat(
        [shuffled, pd.DataFrame([shuffled.iloc[0].to_dict()], index=["not-a-date"])]
    )
    cleaned = clean_frame(with_bad_idx)
    assert cleaned.valid is True and cleaned.frame is not None
    assert cleaned.bars_count == 3
    assert list(cleaned.frame.index) == sorted(cleaned.frame.index)
    assert cleaned.frame.loc[base.index[5], "close"] == 999.25

    # gapped boundary: 15 calendar days -> False; 16 calendar days -> True; gap before last 140 -> False.
    dates_15 = [date(2026, 11, 1), date(2026, 11, 16)]
    df_gap15 = _make_ohlcv(2, end_date=t_date, seed=33)
    df_gap15.index = pd.DatetimeIndex(dates_15)
    assert clean_frame(df_gap15).gapped is False

    dates_16 = [date(2026, 11, 1), date(2026, 11, 17)]
    df_gap16 = _make_ohlcv(2, end_date=t_date, seed=33)
    df_gap16.index = pd.DatetimeIndex(dates_16)
    assert clean_frame(df_gap16).gapped is True

    df_old_gap = _make_ohlcv(160, end_date=t_date, seed=34)
    idx_list = list(df_old_gap.index)
    # Shift first 15 bars back by 30 days (gap sits between bars -146 and -145, outside last 140).
    shifted = [ts - pd.Timedelta(days=30) for ts in idx_list[:15]] + idx_list[15:]
    df_old_gap.index = pd.DatetimeIndex(shifted)
    assert clean_frame(df_old_gap).gapped is False


def test_classify_fresh_stale_ahead_and_missing():
    t_date = date(2026, 12, 14)

    # Fresh
    df_fresh = _make_ohlcv(30, end_date=t_date, seed=40)
    c_fresh = classify(df_fresh, t_date)
    assert c_fresh.status == "fresh" and c_fresh.last_bar_date == t_date

    # Stale: last bar earlier than T (suspended)
    df_stale = _make_ohlcv(30, end_date=t_date - timedelta(days=1), seed=40)
    c_stale = classify(df_stale, t_date)
    assert c_stale.status == "stale" and c_stale.last_bar_date == t_date - timedelta(days=1)

    # Stale: last bar on T but volume == 0 or close <= 0
    df_zero_vol = df_fresh.copy()
    df_zero_vol.iloc[-1, df_zero_vol.columns.get_loc("volume")] = 0.0
    assert classify(df_zero_vol, t_date).status == "stale"

    df_bad_close = df_fresh.copy()
    df_bad_close.iloc[-1, df_bad_close.columns.get_loc("close")] = np.nan
    assert classify(df_bad_close, t_date).status == "stale"

    # Ahead: last bar > T -> missing (reason='ahead'), NEVER truncated!
    df_ahead = _make_ohlcv(30, end_date=t_date + timedelta(days=1), seed=40)
    c_ahead = classify(df_ahead, t_date)
    assert c_ahead.status == "missing" and c_ahead.reason == "ahead"
    assert compute_rows([MemberInput("cn_stock", "600000.SH", df_ahead)], t_date) == {}


def test_amount_normalization_and_same_code_different_types():
    t_date = date(2026, 12, 14)
    df_stock = _make_ohlcv(160, end_date=t_date, seed=51)
    df_etf = _make_ohlcv(160, end_date=t_date, seed=52)
    df_tdx = _make_ohlcv(160, end_date=t_date, seed=53)

    # 1. Default tickflow CN yuan (multiplier 1.0) vs tdx fallback (NULL amount_20d_med).
    rows = compute_rows(
        [
            MemberInput("cn_stock", "510300.SH", df_stock, source="tickflow"),
            MemberInput("etf", "510300.SH", df_etf, source="tickflow"),
            MemberInput("cn_stock", "000001.SZ", df_tdx, source="tdx"),
        ],
        t_date,
    )
    assert set(rows.keys()) == {
        ("cn_stock", "510300.SH"),
        ("etf", "510300.SH"),
        ("cn_stock", "000001.SZ"),
    }
    # Same code with two different types keeps completely independent values!
    assert rows[("cn_stock", "510300.SH")].slope20 != rows[("etf", "510300.SH")].slope20
    assert rows[("cn_stock", "510300.SH")].close == float(df_stock["close"].iloc[-1])
    assert rows[("etf", "510300.SH")].close == float(df_etf["close"].iloc[-1])
    assert rows[("cn_stock", "000001.SZ")].source == "tdx"
    assert rows[("cn_stock", "000001.SZ")].amount_20d_med is None

    # 2. Source reporting thousands of yuan (multiplier 1000.0) normalizes to RMB yuan.
    raw_med = float(np.median(df_stock["amount"].iloc[-20:].to_numpy(dtype=float)))
    rows_k = compute_rows(
        [MemberInput("cn_stock", "600000.SH", df_stock, source="tickflow")],
        t_date,
        amount_unit_multipliers={("tickflow", "cn_stock"): 1000.0},
    )
    assert rows_k[("cn_stock", "600000.SH")].amount_20d_med == pytest.approx(raw_med * 1000.0, rel=1e-12)

    # 3. Duplicate canonical (type, code) key rejected.
    with pytest.raises(ValueError, match="duplicate canonical member key"):
        compute_rows(
            [
                MemberInput("cn_stock", "600000.SH", df_stock),
                MemberInput("cn_stock", "600000.SH", df_etf),
            ],
            t_date,
        )


# ---- ETF positive segment classification ------------------------------------


def test_is_etf_code_positive_segments():
    for valid_etf in (
        "510300.SH",
        "518880.SH",
        "520500.SH",
        "560000.SH",
        "588000.SH",
        "159919.SZ",
        "159001.SZ",
    ):
        assert is_etf_code(valid_etf) is True, valid_etf

    for non_etf in (
        "501018.SH",  # SSE LOF
        "500001.SH",  # SSE closed-end
        "161725.SZ",  # SZSE LOF
        "161226.SZ",  # SZSE LOF
        "600000.SH",  # SSE equity
        "000001.SZ",  # SZSE equity
        "830799.BJ",  # BSE
        "510300",  # missing suffix
        "510300.sh",  # lowercase suffix
        "15999.SZ",  # wrong digit count
        "1599999.SZ",  # wrong digit count
    ):
        assert is_etf_code(non_etf) is False, non_etf


# ---- Calendar & due_session / as-of window ----------------------------------


def test_bundled_calendar_and_due_session_windows(tmp_path: Path):
    assert VENUES["cn"].enabled is True
    assert VENUES["cn"].settle_at == SETTLE_AT == time(15, 30)
    assert VENUES["cn"].verify_at == VERIFY_AT == time(18, 0)
    assert VENUES["cn"].reconcile_gap_s == RECONCILE_GAP_S == 600
    assert VENUES["cn"].finality_volume_ratio == FINALITY_VOLUME_RATIO == 0.3
    assert VENUES["cn"].cn_stock_floors == {"SSE": 2100, "SZSE": 2700}
    assert VENUES["hk"].enabled is False

    cal = load_calendar("cn")
    assert cal.covered_through >= date(2027, 12, 31)
    assert all(h.weekday() < 5 for h in cal.holidays)
    assert is_trading_day(date(2026, 12, 14), cal) is True  # Mon regular session
    assert is_trading_day(date(2026, 12, 12), cal) is False  # Sat weekend
    assert is_trading_day(date(2026, 12, 13), cal) is False  # Sun weekend
    assert is_trading_day(date(2026, 10, 1), cal) is False  # National Day holiday

    with pytest.raises(CalendarUnavailableError):
        is_trading_day(cal.covered_through + timedelta(days=1), cal)

    # Trading day before SETTLE_AT (15:29:59) -> not_due (both scheduled and manual).
    assert due_session("cn", datetime(2026, 12, 14, 15, 29, 59, tzinfo=CN_TZ), manual=False).status == "not_due"
    assert due_session("cn", datetime(2026, 12, 14, 15, 29, 59, tzinfo=CN_TZ), manual=True).status == "not_due"

    # Exact SETTLE_AT (15:30:00 local, or 07:30:00 UTC) -> due for T=D, window ends next trading day 00:00.
    res_settle = due_session("cn", datetime(2026, 12, 14, 15, 30, 0, tzinfo=CN_TZ), manual=False)
    assert res_settle.status == "due"
    assert res_settle.session_date == date(2026, 12, 14)
    assert res_settle.window_start == datetime(2026, 12, 14, 15, 30, 0, tzinfo=CN_TZ)
    assert res_settle.window_end == datetime(2026, 12, 15, 0, 0, 0, tzinfo=CN_TZ)

    res_utc = due_session("cn", datetime(2026, 12, 14, 7, 30, 0, tzinfo=UTC), manual=False)
    assert res_utc.status == "due" and res_utc.session_date == date(2026, 12, 14)

    # Holiday weekday: scheduled -> non_session (date = holiday); manual -> due for prev trading day.
    hol_sched = due_session("cn", datetime(2026, 10, 1, 15, 43, tzinfo=CN_TZ), manual=False)
    assert hol_sched.status == "non_session" and hol_sched.session_date == date(2026, 10, 1)

    hol_manual = due_session("cn", datetime(2026, 10, 1, 10, 0, tzinfo=CN_TZ), manual=True)
    assert hol_manual.status == "due"
    assert hol_manual.session_date == date(2026, 9, 30)
    assert hol_manual.window_end == datetime(2026, 10, 8, 0, 0, 0, tzinfo=CN_TZ)

    # Weekend: Saturday scheduled -> non_session; Saturday manual -> due for Friday.
    sat_sched = due_session("cn", datetime(2026, 12, 12, 10, 0, tzinfo=CN_TZ), manual=False)
    assert sat_sched.status == "non_session" and sat_sched.session_date == date(2026, 12, 12)

    sat_man = due_session("cn", datetime(2026, 12, 12, 10, 0, tzinfo=CN_TZ), manual=True)
    assert sat_man.status == "due" and sat_man.session_date == date(2026, 12, 11)
    assert sat_man.window_end == datetime(2026, 12, 14, 0, 0, 0, tzinfo=CN_TZ)

    # Monday 00:00:00 and 08:00:00 (trading day) -> not_due (Friday's window ended at 00:00).
    assert due_session("cn", datetime(2026, 12, 14, 0, 0, 0, tzinfo=CN_TZ), manual=True).status == "not_due"
    assert due_session("cn", datetime(2026, 12, 14, 8, 0, 0, tzinfo=CN_TZ), manual=True).status == "not_due"

    # Custom expired calendar JSON -> CalendarUnavailableError.
    cal_file = tmp_path / "short_cal.json"
    cal_file.write_text(
        json.dumps({"venue": "cn", "covered_from": "2026-01-01", "covered_through": "2026-06-30", "holidays": []}),
        encoding="utf-8",
    )
    short_cal = load_calendar(cal_file)
    assert isinstance(short_cal, TradingCalendar)
    with pytest.raises(CalendarUnavailableError):
        due_session("cn", datetime(2026, 7, 1, 15, 43, tzinfo=CN_TZ), calendar=short_cal)


# ---- publication_check ------------------------------------------------------


def test_publication_check_passes_and_rejects_failure_modes():
    t_date = date(2026, 12, 14)
    sh = _make_ohlcv(30, end_date=t_date, seed=61)
    sz = _make_ohlcv(30, end_date=t_date, seed=62)
    # Set deterministic prior 20-day volume = 1_000_000 and T volume = 300_000 (exact 30%).
    for df in (sh, sz):
        df.iloc[-21:-1, df.columns.get_loc("volume")] = 1_000_000.0
        df.iloc[-1, df.columns.get_loc("volume")] = 300_000.0

    reads1 = {"510300.SH": sh.copy(), "159919.SZ": sz.copy()}
    reads2 = {"510300.SH": sh.copy(), "159919.SZ": sz.copy()}

    # 1. Exact 30% volume + matching two independent HTTP reads -> PASS.
    ok = publication_check(reads1, reads2, t_date, first_http_attempts=1, second_http_attempts=1)
    assert ok.passed is True

    # 2. Second read served from cache (0 HTTP attempts) -> FAIL.
    cached = publication_check(reads1, reads2, t_date, first_http_attempts=1, second_http_attempts=0)
    assert cached.passed is False and cached.reason == "cache_hit_no_http"

    # 3. Stable incomplete bar at 29.9% volume -> FAIL (low_volume).
    sh_low = sh.copy()
    sh_low.iloc[-1, sh_low.columns.get_loc("volume")] = 299_000.0
    low = publication_check(
        {"510300.SH": sh_low, "159919.SZ": sz},
        {"510300.SH": sh_low.copy(), "159919.SZ": sz.copy()},
        t_date,
    )
    assert low.passed is False and low.reason == "low_volume"

    # 4. Delayed benchmark (last bar < T) -> FAIL (not_on_session_date).
    delayed = publication_check(
        {"510300.SH": sh.iloc[:-1], "159919.SZ": sz},
        {"510300.SH": sh.iloc[:-1], "159919.SZ": sz},
        t_date,
    )
    assert delayed.passed is False and delayed.reason == "not_on_session_date"

    # 5. Fingerprint differs between read 1 and read 2 (even only on amount) -> FAIL.
    sz_changed = sz.copy()
    sz_changed.iloc[-1, sz_changed.columns.get_loc("amount")] += 1.0
    changed = publication_check(reads1, {"510300.SH": sh.copy(), "159919.SZ": sz_changed}, t_date)
    assert changed.passed is False and changed.reason == "fingerprint_changed"

    # 6. Missing benchmark -> FAIL.
    missing = publication_check({"510300.SH": sh}, reads2, t_date)
    assert missing.passed is False and missing.reason == "missing_benchmark"

    # 7. Insufficient prior volume history (< 21 bars) -> FAIL.
    short = publication_check(
        {"510300.SH": sh.iloc[-20:], "159919.SZ": sz},
        {"510300.SH": sh.iloc[-20:], "159919.SZ": sz},
        t_date,
    )
    assert short.passed is False and short.reason == "insufficient_volume_history"


# ---- bar_fingerprint --------------------------------------------------------


def test_bar_fingerprint_sensitive_to_every_field_and_nan_stable():
    base = {
        "open": 10.1,
        "high": 10.5,
        "low": 9.9,
        "close": 10.3,
        "volume": 123456.0,
        "amount": 1271596.8,
    }
    fp_base = bar_fingerprint(base)
    assert len(fp_base) == 16 and all(c in "0123456789abcdef" for c in fp_base)
    assert bar_fingerprint(pd.Series(base)) == fp_base

    # Sensitive to any change in each of the 6 fields.
    for field_name in ("open", "high", "low", "close", "volume", "amount"):
        mutated = dict(base)
        mutated[field_name] = np.nextafter(base[field_name], np.inf)
        assert bar_fingerprint(mutated) != fp_base, f"not sensitive to {field_name}"

    # NaN stability across float('nan'), np.nan, -nan, None, and missing amount key.
    nan_variants = [
        dict(base, amount=float("nan")),
        dict(base, amount=np.nan),
        dict(base, amount=float("-nan")),
        dict(base, amount=None),
        {k: v for k, v in base.items() if k != "amount"},
    ]
    fps = {bar_fingerprint(v) for v in nan_variants}
    assert len(fps) == 1 and next(iter(fps)) != fp_base

    # -0.0 normalizes identically to 0.0.
    assert bar_fingerprint(dict(base, amount=-0.0)) == bar_fingerprint(dict(base, amount=0.0))


# ---- next_finality ----------------------------------------------------------


def test_next_finality_gap_fingerprint_and_verify_at_boundaries():
    t_date = date(2026, 12, 14)
    fp1 = "a" * 16
    fp2 = "b" * 16

    # 1. First read: 17:59:59 -> 0 (provisional); exact 18:00:00 -> 2 (verified).
    assert next_finality(None, fp1, datetime(2026, 12, 14, 17, 59, 59, tzinfo=CN_TZ)) == FINALITY_PROVISIONAL
    assert next_finality(None, fp1, datetime(2026, 12, 14, 18, 0, 0, tzinfo=CN_TZ)) == FINALITY_VERIFIED

    # 2. Re-read of provisional row: 599s -> 0, exact 600s + same fp -> 1, 600s + diff fp -> 0.
    t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)
    stored0 = StoredFinality(finality=0, bar_fp=fp1, read_at=t0, is_fresh=True, session_date=t_date)
    assert next_finality(stored0, fp1, t0 + timedelta(seconds=599)) == FINALITY_PROVISIONAL
    assert next_finality(stored0, fp1, t0 + timedelta(seconds=600)) == FINALITY_RECONCILED
    assert next_finality(stored0, fp2, t0 + timedelta(seconds=600)) == FINALITY_PROVISIONAL

    # 3. Re-read at 17:59:59 vs exact 18:00:00 (both same and different fingerprints!).
    t_pre = datetime(2026, 12, 14, 17, 59, 59, tzinfo=CN_TZ)
    t_ver = datetime(2026, 12, 14, 18, 0, 0, tzinfo=CN_TZ)
    recent = StoredFinality(
        finality=0, bar_fp=fp1, read_at=datetime(2026, 12, 14, 17, 55, 0, tzinfo=CN_TZ), session_date=t_date
    )
    assert next_finality(recent, fp1, t_pre) == FINALITY_PROVISIONAL  # only 299s and < 18:00
    assert next_finality(recent, fp1, t_ver) == FINALITY_VERIFIED  # exact 18:00:00 -> 2
    assert next_finality(recent, fp2, t_ver) == FINALITY_VERIFIED  # diff fp at 18:00:00 -> 2

    stored1 = StoredFinality(finality=1, bar_fp=fp1, read_at=t0, is_fresh=True, session_date=t_date)
    assert next_finality(stored1, fp2, t_pre) == FINALITY_PROVISIONAL  # unconfirmed diff before 18:00
    assert next_finality(stored1, fp1, t_ver) == FINALITY_VERIFIED
    assert next_finality(stored1, fp2, t_ver) == FINALITY_VERIFIED  # stale-frozen bar corrected at 18:00

    # 4. Weekend manual run (Saturday 10:00 for Friday T) is >= Friday 18:00 -> 2.
    assert (
        next_finality(
            None,
            fp1,
            datetime(2026, 12, 12, 10, 0, 0, tzinfo=CN_TZ),
            session_date=date(2026, 12, 11),
        )
        == FINALITY_VERIFIED
    )

    # 5. Stale rows never get finality > 0, and a stored stale row cannot reconcile a fresh read.
    assert next_finality(None, None, t_ver, is_fresh=False) == FINALITY_PROVISIONAL
    stored_stale = StoredFinality(finality=0, bar_fp=fp1, read_at=t0, is_fresh=False, session_date=t_date)
    assert next_finality(stored_stale, fp1, t0 + timedelta(seconds=700)) == FINALITY_PROVISIONAL


# ---- job_fingerprint --------------------------------------------------------


def test_job_fingerprint_sensitive_to_incarnation_and_insensitive_to_id_and_created_at():
    base = SimpleNamespace(
        id=10,
        created_at=datetime(2026, 12, 14, 15, 0, 0, tzinfo=UTC),
        incarnation="11111111-1111-4111-8111-111111111111",
        job_name="daily_indicators_scan",
        params={"scope_type": "cn_stock", "max_rpm": 60},
        code=None,
        frequency="1d",
    )
    fp = job_fingerprint(base)
    assert fp is not None and len(fp) == 16 and all(c in "0123456789abcdef" for c in fp)
    assert fp == runner_job_fingerprint(base)

    # Insensitive to id, created_at, and params key order.
    same = SimpleNamespace(
        id=999,
        created_at=datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC),
        incarnation=base.incarnation,
        job_name=base.job_name,
        params={"max_rpm": 60, "scope_type": "cn_stock"},
        code=None,
        frequency="1d",
    )
    assert job_fingerprint(same) == fp

    # Sensitive to incarnation (same id/created_at/params, different incarnation -> different fp!).
    diff_inc = SimpleNamespace(
        **{**vars(base), "incarnation": "22222222-2222-4222-8222-222222222222"}
    )
    assert job_fingerprint(diff_inc) != fp

    # Sensitive to job_name, params, code, frequency.
    for field_name, val in (
        ("job_name", "trend_streak_scan"),
        ("params", {"scope_type": "etf", "max_rpm": 60}),
        ("code", "600000.SH"),
        ("frequency", "1w"),
    ):
        mutated = SimpleNamespace(**{**vars(base), field_name: val})
        assert job_fingerprint(mutated) != fp

    # Fail closed on missing/empty incarnation.
    assert job_fingerprint(SimpleNamespace(**{**vars(base), "incarnation": None})) is None
    assert job_fingerprint(SimpleNamespace(**{**vars(base), "incarnation": ""})) is None
