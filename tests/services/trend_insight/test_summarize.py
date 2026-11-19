"""RulesSummarizer, LlmSummarizer with a fake model, validate_llm_output (§6.8)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.services.trend_insight import (
    LlmOutputError,
    LlmSummarizer,
    RulesSummarizer,
    Subject,
    bars_from_kline,
    compute,
    label,
    make_brief,
    resolve_profile,
    validate_llm_output,
)
from tests.services.trend_insight.helpers import load_bars

PROVIDER = SimpleNamespace(model="fake-model", protocol="openai")
PROFILE = resolve_profile("default")


@pytest.fixture(scope="module")
def brief():
    frame = compute(bars_from_kline(load_bars()), resolve_profile("default"))
    return make_brief(frame, label(frame), subject=Subject("000300", "沪深300"))


def _reply(brief, **over):
    pct = brief.latest["slope20"]["pct"]
    data = {"stance": brief.labels.direction, "headline": "沪深300 趋势小结",
            "body": f"20根斜率位于 {pct}% 分位，截至 {brief.as_of:%Y-%m-%d}。"}
    data.update(over)
    return data


class FakeModel:
    def __init__(self, content=None, *, exc=None, delay=0.0):
        self.content, self.exc, self.delay = content, exc, delay
        self.messages = None

    async def ainvoke(self, messages):
        self.messages = messages
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc:
            raise self.exc
        return SimpleNamespace(content=self.content,
                               usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15})


def _summarizer(model, **kw):
    calls = []

    def factory(provider, *, max_tokens, max_retries):
        calls.append((provider, max_tokens, max_retries))
        return model

    return LlmSummarizer(PROVIDER, model_factory=factory, **kw), calls


async def test_rules_summary(brief):
    s = await RulesSummarizer().summarize(brief)
    assert s.source == "rules" and s.headline.startswith("沪深300 · ")
    assert all(r in s.text for r in brief.labels.reasons)


async def test_llm_valid_output(brief):
    model = FakeModel("```json\n" + json.dumps(_reply(brief), ensure_ascii=False) + "\n```")
    summ, calls = _summarizer(model)
    s = await summ.summarize(brief)
    assert (s.source, s.model, s.fallback_reason) == ("llm", "fake-model", None)
    assert s.headline == "沪深300 趋势小结" and s.usage["total_tokens"] == 15
    assert calls == [(PROVIDER, 800, 2)]
    system, human = model.messages
    assert "stance" in system.content and human.content == brief.to_prompt()


async def test_llm_anthropic_style_blocks(brief):
    blocks = [{"type": "text", "text": json.dumps(_reply(brief), ensure_ascii=False)}]
    s = await _summarizer(FakeModel(blocks))[0].summarize(brief)
    assert s.source == "llm"


@pytest.mark.parametrize("content,reason", [
    ("not json at all", "parse_error"),
    (json.dumps({"stance": "up"}), "parse_error"),
    ("STANCE", "stance_mismatch"),
    ("NUMBER", "unknown_number"),
])
async def test_llm_invalid_output_falls_back(brief, content, reason):
    if content == "STANCE":
        wrong = "up" if brief.labels.direction != "up" else "down"
        content = json.dumps(_reply(brief, stance=wrong))
    elif content == "NUMBER":
        content = json.dumps(_reply(brief, body="目标价 98765.4321"), ensure_ascii=False)
    s = await _summarizer(FakeModel(content))[0].summarize(brief)
    assert s.source == "rules_fallback" and s.fallback_reason == reason
    assert s.text == (await RulesSummarizer().summarize(brief)).text
    assert s.model == "fake-model"


async def test_llm_provider_error_and_timeout(brief):
    s = await _summarizer(FakeModel(exc=RuntimeError("429")))[0].summarize(brief)
    assert (s.source, s.fallback_reason) == ("rules_fallback", "provider_error")
    s = await _summarizer(FakeModel("{}", delay=1.0), timeout_s=0.01)[0].summarize(brief)
    assert (s.source, s.fallback_reason) == ("rules_fallback", "timeout")

    def broken_factory(*a, **k):
        raise ValueError("unsupported protocol")

    s = await LlmSummarizer(PROVIDER, model_factory=broken_factory).summarize(brief)
    assert s.fallback_reason == "provider_error"


def test_validate_llm_output_number_normalisation(brief):
    pct = brief.latest["slope20"]["pct"]
    full_width = str(pct).translate(str.maketrans("0123456789", "０１２３４５６７８９"))
    data = validate_llm_output(_reply(brief, body=f"分位 {full_width}％"), brief)
    assert data["stance"] == brief.labels.direction
    with pytest.raises(LlmOutputError) as err:
        validate_llm_output(_reply(brief, dissent="另有 31415 的看法"), brief)
    assert err.value.reason == "unknown_number"


# ------------------------------------------------------------------ number whitelist contrasts


def _number_ok(brief, body):
    try:
        validate_llm_output(_reply(brief, body=body), brief)
    except LlmOutputError as exc:
        assert exc.reason in ("unknown_number", "unsupported_number")
        return False
    return True


def test_whitelist_keeps_sign(brief):
    from app.services.trend_insight.frame import num_str

    v = brief.latest["slope20"]["value"]
    assert v and v < 0                                   # fixture's last short slope is negative
    assert _number_ok(brief, f"短斜率为 {num_str(v)}")
    assert not _number_ok(brief, f"短斜率为 {num_str(-v)}")
    assert _number_ok(brief, f"短斜率为 −{num_str(-v)}")        # U+2212 minus


def test_whitelist_matches_whole_dates_and_times(brief):
    import pandas as pd

    day = brief.as_of
    assert _number_ok(brief, f"截至 {day:%Y-%m-%d}")
    assert _number_ok(brief, f"截至 {day.year}年{day.month}月{day.day}日，即 {day.month}月{day.day}日")
    other = day + pd.Timedelta(days=22)
    assert not _number_ok(brief, f"截至 {other:%Y-%m-%d}")       # its pieces exist, the date does not
    assert not _number_ok(brief, f"截至 {day:%Y-%m-%d} 10:30")


def test_whitelist_compares_exponents_by_value(brief):
    assert not _number_ok(brief, "倍数 20e60")
    assert _number_ok(brief, f"窗口 {PROFILE.percentile_window / 100:g}e2 根")


def test_whitelist_percent_only_on_percentiles(brief):
    pct = brief.latest["slope20"]["pct"]
    assert _number_ok(brief, f"分位 {pct}%")
    assert _number_ok(brief, f"近 {PROFILE.percentile_window} 根")
    assert not _number_ok(brief, f"收益 {PROFILE.percentile_window}%")


def test_whitelist_folds_full_width_and_thousands(brief):
    from app.services.trend_insight.frame import num_str

    close = brief.recent["close"][-1]
    assert close >= 1000
    whole, _, frac = num_str(close).partition(".")
    grouped = f"{int(whole):,}" + (f".{frac}" if frac else "")
    assert _number_ok(brief, f"收盘 {grouped}")
    full = num_str(close).translate(str.maketrans("0123456789.", "０１２３４５６７８９．"))
    assert _number_ok(brief, f"收盘 {full}")
    assert not _number_ok(brief, f"收盘 {grouped}1")


def _brief_at(day):
    import pandas as pd

    frame = compute(bars_from_kline(load_bars()), PROFILE)
    i = list(frame.data.index).index(pd.Timestamp(day))
    return make_brief(frame, label(frame, at=i), subject=Subject("000300", "沪深300"), at=i)


def _verdict(brief, body):
    try:
        validate_llm_output(_reply(brief, body=body), brief)
    except LlmOutputError as exc:
        return exc.reason
    return "ok"


def test_whitelist_sign_right_after_cjk(brief):
    assert brief.as_of.strftime("%Y-%m-%d") == "2024-08-09"
    assert brief.latest["slope20"]["value"] == -6.34e-05
    assert _verdict(brief, "二十根斜率为-0.0000634，短期与长期都不向上。") == "ok"   # was killed in r2
    assert _verdict(brief, "二十根斜率为+0.0000634") == "unknown_number"
    assert _verdict(brief, "斜率为−0.000063400") == "ok"


def test_whitelist_rejects_flipped_sign():
    b = _brief_at("2023-07-28")
    assert b.latest["slope20"]["value"] == 0.403
    assert _verdict(b, "短斜率为0.403") == "ok"
    assert _verdict(b, "短斜率为-0.403") == "unknown_number"
    assert _verdict(b, "短斜率为－0.403") == "unknown_number"          # full-width minus


def test_whitelist_leading_point_is_a_whole_number(brief):
    assert brief.spec.change_lag == 5
    assert _verdict(brief, "斜率为.5") == "unknown_number"            # 0.5, not the lag 5
    lagged = brief.latest["slope20"]["chg"]
    assert 0 < lagged < 1
    assert _verdict(brief, "变化为" + str(lagged)[1:]) == "ok"         # ".402" == 0.402


def test_whitelist_chinese_numerals(brief):
    assert _verdict(brief, "收盘价为九万八千七百六十五点四三") == "unsupported_number"
    assert _verdict(brief, "分位在百分之五十二") == "unsupported_number"
    assert _verdict(brief, "约十万手") == "unsupported_number"
    assert _verdict(brief, "二百五十根内的强弱档是中性，近二十日走弱。") == "ok"
    assert _verdict(brief, "再强一点、万一转向、千万留意。") == "ok"


def test_whitelist_reasonable_summaries_pass():
    """The four reasonable narratives of the r2 experiment all pass now."""
    july, aug = _brief_at("2023-07-28"), _brief_at("2024-08-09")
    assert _verdict(july, "截至2023年07月28日，短期与长期均向上，20根斜率处于83%，表现偏强。") == "ok"
    assert _verdict(aug, "截至08月09日，短长都不向上。20根斜率为 −0.000063400，近250根的分位为52%。") == "ok"
    assert _verdict(aug, "二十根斜率为-0.0000634，短期与长期都不向上。") == "ok"
    assert _verdict(aug, "2024年8月9日，短长均不向上；二百五十根内的强弱档是中性。") == "ok"


@pytest.mark.parametrize("body", [
    "斜率 -0.0000634" + "0" * 70 + "1",                  # 82 characters
    "斜率 1e-2000000",                                     # underflow
    "斜率 1e-401",                                         # |exponent| > 400
    "斜率 1e999999",                                       # overflow / expansion
    "斜率 " + "9" * 5000,
])
def test_whitelist_unsupported_numbers_are_bounded(brief, body):
    import time
    import tracemalloc

    tracemalloc.start()
    t0 = time.perf_counter()
    with pytest.raises(LlmOutputError) as err:
        validate_llm_output(_reply(brief, body=body), brief)
    elapsed = time.perf_counter() - t0
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert err.value.reason == "unsupported_number"
    assert len(str(err.value)) < 120 and elapsed < 1.0 and peak < 2_000_000


def test_whitelist_long_mantissa_is_not_rounded(brief):
    assert _verdict(brief, "斜率 -0.000063400000000000000000000000000001") == "unknown_number"  # 39 digits
    assert _verdict(brief, "斜率 -0.0000634" + "0" * 60 + "1") == "unknown_number"  # 72 chars: compared
    assert _verdict(brief, "斜率 -0.000063400000000000000000000000000000") == "ok"


def test_whitelist_equivalent_exponents(brief):
    from app.services.trend_insight import extract_numbers

    assert extract_numbers("1e-2、0.01、10e-3、0.0100、1E-2") == ["0.01"] * 5
    assert extract_numbers("6.34e-5 与 -6.34E-05") == ["0.0000634", "-0.0000634"]
    assert _verdict(brief, "斜率 -6.34e-5") == "ok"
    assert _verdict(brief, "斜率 -6.34e-6") == "unknown_number"


def test_unknown_number_detail_is_short(brief):
    with pytest.raises(LlmOutputError) as err:
        validate_llm_output(_reply(brief, body="数 " + "1" * 39 + "、" + "2" * 39), brief)
    assert err.value.reason == "unknown_number"
    assert all(len(p) <= 20 for p in str(err.value).split(": ", 1)[1].split(", "))
    with pytest.raises(LlmOutputError) as err:
        validate_llm_output(_reply(brief, stance="x" * 5000), brief)
    assert err.value.reason == "stance_mismatch" and len(str(err.value)) < 100


def test_system_prompt_requires_arabic_digits():
    from app.services.trend_insight.summarize import SYSTEM_PROMPT

    assert "数字一律用阿拉伯数字" in SYSTEM_PROMPT


# ------------------------------------------------------------------ malformed replies


async def test_malformed_content_block_falls_back_to_rules(brief):
    for content in ([{"type": "text", "text": None}], [object()], 42, None):
        s = await _summarizer(FakeModel(content))[0].summarize(brief)
        assert (s.source, s.fallback_reason) == ("rules_fallback", "parse_error"), content


async def test_unreadable_usage_does_not_block_parsing(brief):
    class Reply:
        content = json.dumps(_reply(brief), ensure_ascii=False)

        @property
        def usage_metadata(self):
            raise RuntimeError("boom")

    class Model:
        async def ainvoke(self, messages):
            return Reply()

    s = await _summarizer(Model())[0].summarize(brief)
    assert s.source == "llm" and s.usage is None


async def test_cancellation_propagates(brief):
    with pytest.raises(asyncio.CancelledError):
        await _summarizer(FakeModel(exc=asyncio.CancelledError()))[0].summarize(brief)


# ---------------------------------------------------------------------------------------- round 3
def test_whitelist_chinese_minus_is_a_sign():
    july = _brief_at("2023-07-28")                       # slope20 = 0.403
    assert _verdict(july, "20根斜率为0.403") == "ok"
    assert _verdict(july, "20根斜率为负0.403") == "unknown_number"
    assert _verdict(july, "20根斜率为 负 0.403") == "ok"   # not glued to the digits: a word
    assert _verdict(july, "负面因素有限，20根斜率为0.403") == "ok"


@pytest.mark.parametrize(("body", "verdict"), [
    ("收盘为九百九十九元", "unsupported_number"),          # undisclosed integer as a value
    ("收盘价九百九十九", "unsupported_number"),
    ("20根斜率约为三倍", "unsupported_number"),
    ("分位为五十二", "unsupported_number"),
    ("百分之八十三", "unsupported_number"),                # 百分之 always spells a value
    ("回看窗口是九百九十九根", "unknown_number"),           # a window the brief does not have
    ("近三十日走弱", "unknown_number"),
    ("近二十根与六十日都不向上", "ok"),                     # the brief's windows
    ("二百五十根内的强弱档中性", "ok"),
    ("近五根变化为正", "ok"),                              # change_lag
    ("短长方向一致，一直不向上，上一根也是，两者同向", "ok"),  # words, not numbers
    ("十分明显的下行", "ok"),
])
def test_whitelist_chinese_numerals_in_value_context(body, verdict):
    assert _verdict(_brief_at("2024-08-09"), body) == verdict


def test_full_width_comma_groups_only_valid_thousands():
    from app.services.trend_insight.brief import extract_numbers

    assert extract_numbers("３，２２２．０") == ["3222"]
    assert extract_numbers("20，60") == ["20", "60"]
    assert extract_numbers("1，2345") == ["1", "2345"]
    assert _verdict(_brief_at("2024-08-09"), "收盘３，２２２．０，近20，60根都不向上") == "ok"


def _tiny_slope_brief():
    """A brief whose short slope is ~1.75e-39 (the last close zeroes the weighted regression)."""
    import numpy as np

    from app.services.strategy.momentum.scorers import _weight_terms
    from tests.services.trend_insight.helpers import kline

    prices = 100 + 2 * np.sin(np.arange(80) * 0.91)
    w, _, xc, _ = _weight_terms(20, "quadratic")
    coef = w * xc
    prices[-1] = np.exp(-np.dot(coef[:-1], np.log(prices[-20:-1])) / coef[-1])
    frame = compute(bars_from_kline(kline(prices)), PROFILE)
    return make_brief(frame, label(frame), subject=Subject("000300", "沪深300"))


def test_tiny_values_render_short_and_compare_exactly():
    import re
    from decimal import Decimal

    from app.services.trend_insight.frame import num_str

    brief = _tiny_slope_brief()
    value = brief.latest["slope20"]["value"]
    assert 0 < value < 1e-38
    prompt = brief.to_prompt()
    shown = num_str(value)
    assert shown in prompt and "e-39" in shown
    assert max(len(t) for t in re.findall(r"[-+.\de]+", prompt)) <= 20      # no 0.000…0175 strings
    positional = format(Decimal(shown), "f")                                  # 0.000…00175, 42 chars
    assert len(positional) > 40
    for body in (f"20根斜率为{shown}", f"20根斜率为{positional}", f"20根斜率为{shown.upper()}"):
        assert _verdict(brief, body) == "ok", body
    assert _verdict(brief, "20根斜率为1.76e-39") == "unknown_number"
    assert _verdict(brief, "20根斜率为-1.75e-39") == "unknown_number"
    assert _verdict(brief, "斜率 5e-324") == "unknown_number"                   # smallest double: comparable
