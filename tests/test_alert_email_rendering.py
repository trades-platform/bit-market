"""Tests for rendering a stored alert payload as an email.

The renderer is pure, so these run on a machine that cannot reach an SMTP server
-- which is the case here, and the reason the delivery step is verified
separately on a host with outbound mail.
"""

import re
from pathlib import Path

import pytest

from app.services.scheduler.channels.email import _send_sync
from app.services.scheduler.channels.render import render_alert
from app.services.scheduler.jobs import bootstrap_jobs
from app.services.scheduler.registry import HitField, job_registry

bootstrap_jobs()

BOLL_FIELDS = job_registry.get("boll_band_touch").hit_fields


def _group_payload(n: int = 2, scanned: int = 15) -> dict:
    return {
        "job_name": "boll_band_touch",
        "job_display_name": "ETF科技分组布林轨触碰",
        "matched": [
            {
                "code": f"51298{i}",
                "type": "etf",
                "name": f"标的{i}",
                "frequency": "1d",
                "band": "upper",
                "period": 20,
                "std": 2.0,
                "price": 0.867,
                "percent_b": 0.837,
                "upper": 0.8942,
                "mid": 0.8107,
                "lower": 0.7272,
            }
            for i in range(n)
        ],
        "scanned": scanned,
        "matched_count": n,
    }


def _flat_payload() -> dict:
    return {
        "job_name": "ma_streak",
        "job_display_name": "588000",
        "code": "588000",
        "type": "etf",
        "name": "科创50ETF",
        "frequency": "5m",
        "ma_period": 60,
        "streak": 10,
        "close": 1.779,
        "ma": 1.7882,
    }


# --- subject ---------------------------------------------------------------


def test_subject_carries_the_counts():
    subject, _, _ = render_alert(_group_payload(2, 15), BOLL_FIELDS)
    assert "ETF科技分组布林轨触碰" in subject
    assert "2/15" in subject


def test_subject_distinguishes_two_alerts_from_one_job():
    small, _, _ = render_alert(_group_payload(1, 15), BOLL_FIELDS)
    large, _, _ = render_alert(_group_payload(12, 15), BOLL_FIELDS)
    assert small != large


def test_subject_of_a_single_instrument_alert_names_it():
    subject, _, _ = render_alert(_flat_payload(), ())
    assert "588000" in subject
    assert "科创50ETF" in subject


def test_subject_has_no_bracketed_prefix():
    for payload in (_group_payload(), _flat_payload()):
        subject, _, _ = render_alert(payload, BOLL_FIELDS)
        assert not subject.startswith("[")


# --- html body -------------------------------------------------------------


def test_html_body_has_one_row_per_matched_instrument():
    _, _, html_body = render_alert(_group_payload(3), BOLL_FIELDS)
    assert html_body.count("<tr>") == 4  # header + 3 targets


def test_html_columns_follow_the_declared_fields():
    _, _, html_body = render_alert(_group_payload(1), BOLL_FIELDS)
    for label in ("代码", "名称", "轨道", "%B", "价格", "下轨", "中轨", "上轨"):
        assert f">{label}</th>" in html_body
    # The timeframe rides with the band rather than standing as its own column.
    assert "日K 上轨" in html_body


def test_html_is_styled_inline_only():
    _, _, html_body = render_alert(_group_payload(), BOLL_FIELDS)
    assert "<style" not in html_body
    assert 'style="' in html_body


# --- escaping --------------------------------------------------------------


def test_a_name_containing_markup_is_escaped():
    payload = _group_payload(1)
    payload["matched"][0]["name"] = '<script>alert("x")</script>'
    _, _, html_body = render_alert(payload, BOLL_FIELDS)

    assert "<script>" not in html_body
    assert "&lt;script&gt;" in html_body
    # The table structure survives: header row plus the one target.
    assert html_body.count("<tr>") == 2


def test_an_ampersand_in_a_name_does_not_break_the_markup():
    payload = _group_payload(1)
    payload["matched"][0]["name"] = "A&B"
    _, _, html_body = render_alert(payload, BOLL_FIELDS)
    assert "A&amp;B" in html_body


# --- plain alternative -----------------------------------------------------


def test_plain_body_carries_the_same_instruments_and_values():
    _, plain, html_body = render_alert(_group_payload(2), BOLL_FIELDS)
    for code in ("512980", "512981"):
        assert code in plain
        assert code in html_body
    assert "0.8370" in plain  # the %B is present, not just the codes
    assert "命中 2" in plain


def test_plain_body_is_not_markup():
    _, plain, _ = render_alert(_group_payload(), BOLL_FIELDS)
    assert "<table" not in plain
    assert "<td" not in plain


# --- fallbacks -------------------------------------------------------------


def test_a_job_with_no_declared_fields_still_renders_a_table():
    payload = _group_payload(1)
    payload["job_name"] = "some_future_job"
    _, plain, html_body = render_alert(payload, ())  # nothing declared

    assert html_body.count("<tr>") == 2
    # Its recorded findings appear as columns, minus what the row already shows.
    assert ">percent_b</th>" in html_body
    assert ">code</th>" not in html_body
    assert "0.8370" in plain


def test_a_legacy_payload_without_name_or_type_renders():
    payload = _group_payload(1)
    payload["matched"][0].pop("name")
    payload["matched"][0].pop("type")
    _, plain, html_body = render_alert(payload, BOLL_FIELDS)
    assert "512980" in html_body
    assert "512980" in plain


def test_a_payload_with_no_targets_does_not_raise():
    payload = {"job_name": "x", "job_display_name": "手工记录", "note": "no targets"}
    subject, plain, html_body = render_alert(payload, ())
    assert "手工记录" in subject
    assert "no targets" in plain
    assert "no targets" in html_body


# --- message assembly ------------------------------------------------------


class _FakeServer:
    """Captures the message instead of talking to an SMTP host."""

    sent = []

    def __init__(self, *_args, **_kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def starttls(self):
        pass

    def login(self, *_args):
        pass

    def send_message(self, message):
        _FakeServer.sent.append(message)


@pytest.fixture(autouse=True)
def _capture(monkeypatch):
    _FakeServer.sent.clear()
    monkeypatch.setattr("smtplib.SMTP_SSL", _FakeServer)
    monkeypatch.setattr("smtplib.SMTP", _FakeServer)


def _config():
    from app.crud.email_config import SmtpConfig

    return SmtpConfig(
        name="t",
        smtp_host="smtp.example.com",
        smtp_port=465,
        smtp_username="a@example.com",
        smtp_password="pw",
        security="ssl",
        smtp_from="a@example.com",
        recipients=("b@example.com",),
    )


def test_without_an_html_part_the_message_is_plain_text():
    _send_sync(_config(), ["b@example.com"], "s", "body")
    message = _FakeServer.sent[-1]
    assert not message.is_multipart()
    assert message.get_content_type() == "text/plain"


def test_with_an_html_part_the_message_is_multipart_with_plain_first():
    _send_sync(_config(), ["b@example.com"], "s", "body", "<div>x</div>")
    message = _FakeServer.sent[-1]
    assert message.is_multipart()
    assert message.get_content_subtype() == "alternative"
    parts = message.get_payload()
    assert parts[0].get_content_type() == "text/plain"
    assert parts[1].get_content_type() == "text/html"


# --- declaration reaches consumers -----------------------------------------


def test_registered_jobs_declare_their_hit_fields():
    assert job_registry.get("boll_band_touch").hit_fields
    assert job_registry.get("ma_streak").hit_fields
    # A job that reports no per-instrument hits declares none.
    assert job_registry.get("cache_a_share_klines").hit_fields == ()


async def test_the_declaration_reaches_clients_through_meta():
    """Other consumers must be able to read the same declaration the email uses."""
    from app.api.scheduled_job import get_meta

    meta = await get_meta(principal=None)  # an anonymous caller only loses the panel choices
    by_name = {j.name: j for j in meta.job_names}

    boll = by_name["boll_band_touch"]
    assert [f.name for f in boll.hit_fields] == [f.key for f in BOLL_FIELDS]
    assert [f.label for f in boll.hit_fields] == [f.label for f in BOLL_FIELDS]
    assert by_name["cache_a_share_klines"].hit_fields == []


def test_a_declared_template_composes_from_several_keys():
    field = next(f for f in BOLL_FIELDS if f.key == "band")
    assert re.search(r"\{frequency\}.*\{band\}", field.template)


def test_an_incomplete_template_falls_back_to_the_field_itself():
    """A missing key must not strand the literal text around its placeholder."""
    payload = _group_payload(1)
    payload["matched"][0].pop("frequency")
    _, _, html_body = render_alert(payload, (HitField("band", "轨道", "{frequency} {band}"),))
    assert "{frequency}" not in html_body
    assert "上轨" in html_body

    # The orphan case: the template's literal prefix belongs to the missing key.
    target = {"code": "600000", "ma": 1.7882}  # no ma_period
    _, plain, _ = render_alert(
        {"job_name": "x", "matched": [target], "scanned": 1, "matched_count": 1},
        (HitField("ma", "均线", "MA{ma_period} {ma}"),),
    )
    assert "MA " not in plain
    assert "1.7882" in plain


def test_html_is_a_complete_document():
    _, _, html_body = render_alert(_group_payload(), BOLL_FIELDS)
    assert html_body.startswith("<html>")
    assert html_body.endswith("</html>")
    assert 'charset="utf-8"' in html_body


def test_a_payload_with_no_identity_still_renders():
    """`render_alert` is pure and callable outside the runner; a missing identity
    must cost a vague subject, not a lost notification."""
    from app.services.scheduler.channels.render import render_alert

    subject, plain, html = render_alert(
        {"matched": [{"code": "600000", "frequency": "1d"}], "scanned": 3, "matched_count": 1}
    )
    assert subject and plain and html


# --------------------------------------------------------------------------- headline / notes (strategy alerts)


def _headline_payload(**extra) -> dict:
    return {
        **_group_payload(n=1),
        "matched_count": 0,
        "headline": "2026-10-15 · 空仓 · 净值 1.2345",
        "notes": ["模拟盘: 收盘信号, 次日收盘价成交", "前复权价格口径"],
        **extra,
    }


def test_headline_drives_the_subject_instead_of_counts():
    subject, _, _ = render_alert(_headline_payload(), BOLL_FIELDS)
    assert subject == "ETF科技分组布林轨触碰 · 2026-10-15 · 空仓 · 净值 1.2345"
    assert "命中" not in subject and not subject.startswith("[")


def test_headline_and_notes_open_both_bodies_before_the_counts():
    _, plain, html_body = render_alert(_headline_payload(), BOLL_FIELDS)
    lines = plain.splitlines()
    assert lines[:3] == ["2026-10-15 · 空仓 · 净值 1.2345", "- 模拟盘: 收盘信号, 次日收盘价成交", "- 前复权价格口径"]
    assert plain.index("前复权价格口径") < plain.index("扫描")
    body = html_body.split("<body>", 1)[1]
    assert body.index("净值 1.2345") < body.index("<table") < body.index("扫描")
    assert body.index("<li>前复权价格口径</li>") < body.index("<table")


def test_headline_and_notes_are_escaped():
    subject, _, html_body = render_alert(_headline_payload(headline="<b>x</b>", notes=["<i>n</i>"]), BOLL_FIELDS)
    assert "<b>x</b>" not in html_body and "&lt;b&gt;x&lt;/b&gt;" in html_body
    assert "&lt;i&gt;n&lt;/i&gt;" in html_body and subject.endswith("<b>x</b>")


def test_cash_row_renders_as_a_table_row():
    payload = _headline_payload()
    payload["matched"].append({"code": "CASH", "type": "cash", "name": "目标现金", "frequency": "1d"})
    _, plain, html_body = render_alert(payload, BOLL_FIELDS)
    assert "目标现金" in plain and html_body.count("<tr>") == 3


@pytest.mark.parametrize("extra", [{}, {"headline": "", "notes": []}, {"headline": None, "notes": "x"}])
def test_without_headline_output_is_unchanged(extra):
    base = _group_payload()
    assert render_alert({**base, **extra}, BOLL_FIELDS) == render_alert(base, BOLL_FIELDS)
    subject, plain, html_body = render_alert(base, BOLL_FIELDS)
    assert subject == "ETF科技分组布林轨触碰 · 命中 2/15"
    assert plain.startswith("512980 标的0") and "<body><table" in html_body


def test_a_legacy_panel_summary_source_keeps_the_agent_label():
    from app.services.scheduler.channels.render import _format

    assert _format("summary_source", "panel") == _format("summary_source", "agent") == "agent 讨论"


# --- ma_cross_candle -------------------------------------------------------------

CANDLE_FIELDS = job_registry.get("ma_cross_candle").hit_fields
ALERT_VIEW = Path(__file__).resolve().parent.parent / "frontend" / "src" / "views" / "AdminAlertView.vue"


def _candle_hit(code: str = "512980", **over) -> dict:
    hit = {
        "code": code,
        "type": "etf",
        "name": "科技ETF",
        "market": "cn_etf",
        "frequency": "1d",
        "fast": 20,
        "slow": 60,
        "lookback": 5,
        "pattern": "dead_bullish",
        "cross_bars": 5,
        "cross_days": 5.0,
        "pct_change": 1.85,
        "lookback_pct": -2.4,
        "open": 0.861,
        "close": 0.867,
        "ma_fast": 0.8712,
        "ma_slow": 0.8893,
    }
    hit.update(over)
    return hit


def _candle_group(*hits: dict, scanned: int = 10) -> dict:
    return {
        "job_name": "ma_cross_candle",
        "job_display_name": "自选 日K MA20/60死叉后阳线",
        "matched": list(hits),
        "scanned": scanned,
        "matched_count": len(hits),
    }


def test_candle_subject_follows_the_existing_rules():
    subject, _, _ = render_alert(_candle_group(_candle_hit("A"), _candle_hit("B")), CANDLE_FIELDS)
    assert subject == "自选 日K MA20/60死叉后阳线 · 命中 2/10"
    flat = {"job_name": "ma_cross_candle", "job_display_name": "MA20/60叉后反向K线", **_candle_hit()}
    subject, _, _ = render_alert(flat, CANDLE_FIELDS)
    assert subject == "MA20/60叉后反向K线 · 512980 科技ETF"


@pytest.mark.parametrize(
    ("frequency", "bars", "days", "expected"),
    [
        ("1d", 5, 5.0, "第5根日K (5天)"),
        ("5m", 3, 0.06, "第3根5分 (0.06天)"),
        ("1w", 3, 15.0, "第3根周K (15天)"),
        ("1M", 2, 42.0, "第2根月K (42天)"),
        ("1m", 1, 0.01, "第1根1分 (0.01天)"),
    ],
)
def test_candle_position_reads_in_both_bodies(frequency, bars, days, expected):
    payload = _candle_group(_candle_hit(frequency=frequency, cross_bars=bars, cross_days=days))
    _, plain, html_body = render_alert(payload, CANDLE_FIELDS)
    for body in (plain, html_body):
        assert "死叉后阳线" in body
        assert expected in body


def test_candle_percentages_read_signed_in_both_bodies():
    _, plain, html_body = render_alert(_candle_group(_candle_hit()), CANDLE_FIELDS)
    for body in (plain, html_body):
        assert "+1.85%" in body
        assert "近5根 -2.40%" in body
    _, plain, html_body = render_alert(_candle_group(_candle_hit(lookback_pct=None)), CANDLE_FIELDS)
    for body in (plain, html_body):
        assert "近5根 -" in body and "近5根 -2" not in body


@pytest.mark.parametrize(
    ("value", "text"),
    [(1.85, "+1.85%"), (-2.4, "-2.40%"), (6.0, "+6.00%"), (0.0, "0.00%"), (-0.0, "0.00%"),
     (-0.001, "0.00%"), (None, "-"), (float("inf"), "-")],
)
def test_percent_format(value, text):
    from app.services.scheduler.channels.render import _format

    assert _format("pct_change", value) == text
    assert _format("lookback_pct", value) == text


@pytest.mark.parametrize(("value", "text"), [(15.0, "15"), (0.06, "0.06"), (1.5, "1.5"), (3.0, "3"), (-0.0, "0")])
def test_cross_days_format(value, text):
    from app.services.scheduler.channels.render import _format

    assert _format("cross_days", value) == text


def test_market_is_never_a_column():
    for fields in (CANDLE_FIELDS, ()):
        _, plain, html_body = render_alert(_candle_group(_candle_hit()), fields)
        assert "cn_etf" not in plain and "cn_etf" not in html_body
        assert ">market</th>" not in html_body


def _view_source() -> str:
    return ALERT_VIEW.read_text(encoding="utf-8")


def test_the_web_feed_maps_the_same_pattern_labels():
    from app.services.scheduler.channels.render import _ENUM_LABELS

    source = _view_source()
    match = re.search(r"pattern:\s*\{([^}]*)\}", source)
    assert match, "AdminAlertView.vue has no ENUM_LABELS.pattern"
    web = dict(re.findall(r'(\w+):\s*"([^"]*)"', match.group(1)))
    assert web == _ENUM_LABELS["pattern"]


def test_the_web_feed_formats_cross_days_and_percentages_first():
    source = _view_source()
    body = source[source.index("function formatValue") :]
    body = body[: body.index("\n}\n")]
    assert 'key === "cross_days"' in body
    pct = body.index('key === "pct_change" || key === "lookback_pct"')
    assert pct < body.index("Number.isInteger(value)")
    assert "Number.isFinite" in body[pct:]


def test_the_web_feed_treats_market_as_handled():
    source = _view_source()
    block = source[source.index("const HANDLED_KEYS") :]
    block = block[: block.index("])")]
    assert '"market"' in block
