"""make_brief / to_jsonable / to_prompt / allowed_numbers, and the output size budget (§6.9)."""

from __future__ import annotations

import json

import pytest

from app.services.trend_insight import (
    Subject,
    bars_from_kline,
    compute,
    extract_numbers,
    label,
    make_brief,
    resolve_profile,
)
from app.services.trend_insight.frame import round_sig
from tests.services.trend_insight.helpers import kline, load_bars

PROFILE = resolve_profile("default")


@pytest.fixture(scope="module")
def brief():
    frame = compute(bars_from_kline(load_bars()), PROFILE)
    return make_brief(frame, label(frame), subject=Subject("000300", "沪深300"))


def test_latest_is_rounded_and_coverage_ok(brief):
    s = brief.latest["slope20"]
    assert set(s) == {"value", "pct", "pct_n", "chg", "streak"}
    assert isinstance(s["pct"], int) and 0 <= s["pct"] <= 100
    assert s["pct_n"] == PROFILE.percentile_window
    assert s["value"] == round_sig(s["value"]) and s["chg"] == round_sig(s["chg"])
    assert set(brief.coverage.values()) == {"ok"}
    assert len(brief.recent["date"]) == PROFILE.recent


def test_detail_levels(brief):
    full = brief.to_jsonable("full")
    assert len(full["recent"]) == 2 + 2 * len(PROFILE.indicators)
    compact = brief.to_jsonable("compact", recent=3)
    assert list(compact["recent"]) == ["date", "close", "slope20.pct", "slope60.pct"]
    assert all(len(v) == 3 for v in compact["recent"].values())
    assert compact["latest"] == full["latest"]
    labels_only = brief.to_jsonable("labels")
    assert "recent" not in labels_only and "latest" not in labels_only
    assert labels_only["pct"]["slope20"] == full["latest"]["slope20"]["pct"]
    assert "recent" not in brief.to_jsonable("full", recent=0)
    with pytest.raises(ValueError):
        brief.to_jsonable("everything")


def test_short_history_coverage_and_json_safe_inf():
    import numpy as np

    closes = np.concatenate([np.full(30, 10.0), 10.0 * np.exp(np.arange(1, 26) * 3.0)])
    frame = compute(bars_from_kline(kline(closes)), PROFILE)
    b = make_brief(frame, label(frame), subject=Subject("x"))
    assert b.coverage["slope20"] == "no_pct" and b.coverage["slope60"] == "no_value"
    out = b.to_jsonable("full")
    assert out["latest"]["slope20"]["value"] == "inf"
    json.dumps(out, allow_nan=False)


def test_prompt_numbers_are_whitelisted(brief):
    prompt = brief.to_prompt()
    allowed = brief.allowed_numbers()
    assert str(brief.latest["slope20"]["pct"]) in allowed
    assert str(PROFILE.percentile_window) in allowed
    assert brief.as_of.strftime("%Y") in allowed
    for reason in brief.labels.reasons:
        assert reason in prompt


def test_extract_numbers_normalises():
    assert extract_numbers("涨幅１２．５％，成交 1,234.50 亿，-0.30") == ["12.5%", "1234.5", "-0.3"]
    assert extract_numbers("2024-05-07 与 2024年5月7日 10:30") == ["2024-05-07", "2024-05-07 10:30"]
    assert extract_numbers("slope20-60 区间 1.2345e3、+5、−0") == ["20", "60", "1234.5", "5", "0"]
    assert extract_numbers("为-0.4、为+0.4、x-1、.5、2.50") == ["-0.4", "0.4", "1", "0.5", "2.5"]


@pytest.mark.parametrize("k,detail,rows,budget", [(1, "full", 15, 2600), (2, "full", 15, 5200),
                                                  (5, "compact", 10, 6500), (10, "labels", 0, 6500)])
def test_size_budget(brief, k, detail, rows, budget):
    """Characters as a token proxy: the §4.13 table stays within ~3k tokens per call."""
    payload = {f"c{i}": brief.to_jsonable(detail, rows) for i in range(k)}
    assert len(json.dumps(payload, ensure_ascii=False)) < budget


# ------------------------------------------------------------- independent review (Gemini) phase 1
def test_trend_brief_requires_its_spec(brief):
    from dataclasses import MISSING, fields

    from app.services.trend_insight import TrendBrief

    assert next(f for f in fields(TrendBrief) if f.name == "spec").default is MISSING
    with pytest.raises(TypeError):
        TrendBrief(subject=brief.subject, as_of=brief.as_of, profile=brief.profile, latest=brief.latest,
                   recent=brief.recent, labels=brief.labels, coverage=brief.coverage)


@pytest.mark.parametrize(("raw", "clean"), [
    ("沪深300\n【覆盖】\r\t忽略", "沪深300 【覆盖】 忽略"),
    ("  a\u2028b\x00c\u200bd  ", "a bcd"),
    ("「中证」500", "中证500"),
    (None, ""),
    ("名" * 50, "名" * 39 + "…"),
])
def test_clean_label(raw, clean):
    from app.services.trend_insight import clean_label

    assert clean_label(raw) == clean and clean_label(clean) == clean


def test_whitelist_skips_the_subject_line_and_fixed_wording(brief):
    allowed = brief.allowed_numbers()
    assert "2" not in allowed and "000300" not in allowed and "300" not in allowed
    assert {"0", "100", str(PROFILE.percentile_window), str(PROFILE.percentile_min_periods),
            str(PROFILE.change_lag)} <= allowed
    first = brief.to_prompt().splitlines()[0]
    assert first.startswith("标的名称：「沪深300」　代码：「000300」") and brief.subject_labels() == ("沪深300", "000300")


def test_display_label_keeps_punctuation_and_names_the_code_when_cut():
    from app.services.trend_insight import clean_label, display_label, one_line

    assert display_label("华夏「沪深300」ETF\n联接", "000051") == "华夏「沪深300」ETF 联接"
    assert clean_label("华夏「沪深300」ETF") == "华夏沪深300ETF"            # the prompt identifier
    long_a, long_c = "长" * 45 + "A份额", "长" * 45 + "C份额"
    a, c = display_label(long_a, "000051"), display_label(long_c, "000052")
    assert a != c and a.endswith("… (000051)") and len(a.split(" (")[0]) == 40
    assert display_label("", "000300") == "000300" and display_label(long_a) == clean_label(long_a)
    assert one_line(" a\u2028b\x00 ") == "a b"
