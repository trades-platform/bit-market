"""Strategy alert payload, presentation lookup and email rendering (task 4.3)."""

from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from app.services.scheduler.channels.presentation import hit_fields_for
from app.services.scheduler.channels.render import render_alert
from app.services.scheduler.universe import UniverseMember
from app.services.strategy.momentum import CostModel, MinHold, MomentumConfig, Timing, replay
from app.services.strategy.presentation import HIT_FIELDS, JOB_NAME, build_payload, build_run_result, code_rows
from app.services.strategy.runtime import Evaluation, TodayInfo
from tests.momentum_helpers import FixedSignal, bars
from tests.strategy_helpers import at
from tests.test_strategy_runtime import spec

DATES = pd.bdate_range("2026-10-05", periods=8)
NAN = np.nan


def make_eval(rows, *, frames=None, timing=None, capital=100_000.0, costs=None, late=False, codes=("A", "B")):
    scores = pd.DataFrame(rows, index=DATES[: len(rows)], columns=list(codes), dtype=float)
    config = MomentumConfig("t", "t", FixedSignal(scores), top_k=1, hold=MinHold(2, 0))
    frames = frames or {c: bars([10.0] * len(rows), index=DATES[: len(rows)]) for c in codes}
    result = replay(config, frames, list(codes), start_date=DATES[1], capital=capital,
                    costs=costs or CostModel(0.0, 0.0, 0.0, 100), timing=timing)
    s = spec(signal_time="14:50", trigger_params={"time": "14:50:20"}) if (timing and timing.mode == "cutoff") else spec()
    return Evaluation(spec=s, members=[UniverseMember("etf", c, f"名{c}") for c in codes], trigger="schedule",
                      started_at=at(15, 30), status="ok", as_of=result.last.date.date(),
                      signal_basis="close" if not timing or timing.mode == "close" else "cutoff 14:50", late=late,
                      today=TodayInfo(result.last.date.date(), "14:50", {}) if late else None,
                      result=result, committed=len(result.days))


def _rows(payload):
    return {(r["code"], r["name"]): r for r in payload["matched"]}


def test_hit_fields_are_registered_for_the_strategy_job_name():
    assert hit_fields_for(JOB_NAME) == HIT_FIELDS
    assert hit_fields_for("not-a-job") == ()


def test_invested_payload():
    ev = make_eval([[NAN, NAN], [2, 1], [2, 1], [2, 1]])
    p = build_payload(ev)
    a = _rows(p)[("A", "名A")]
    assert a["action"] == "持有" and a["target_weight_pct"] == 100 and a["shares"] > 0
    assert a["primary_gate"] == "pass" and a["gate_note"] == "通过"
    b = _rows(p)[("B", "名B")]
    assert b["action"] == "未入选" and b["rank"] == 2
    assert p["outcome"] == "invested" and p["matched_count"] == 1 and p["scanned"] == 2
    assert p["headline"].startswith(f"{ev.as_of.isoformat()} · 目标 A 名A 100% · 净值 ")
    assert not [r for r in p["matched"] if r["type"] == "cash" and r["name"] == "目标现金"]
    json.dumps(p, allow_nan=False)


def test_pending_exit_names_what_is_still_held():
    ev = make_eval([[NAN, NAN], [2, 1], [2, 1], [2, 1], [NAN, NAN]])
    p = build_payload(ev)
    assert "目标空仓 · 实际持有 A" in p["headline"]
    a = _rows(p)[("A", "名A")]
    assert a["action"] == "卖出" and a["order_status"] == "pending" and a["order_estimated"] is True
    assert a["order_side"] == "卖出" and a["order_shares"] == a["shares"]
    cash = {r["name"]: r for r in p["matched"] if r["type"] == "cash"}
    assert cash["目标现金"]["target_weight_pct"] == 100 and cash["目标现金"]["frequency"] == "1d"
    assert "实际现金" in cash and cash["实际现金"]["actual_weight_pct"] < 100
    assert p["outcome"] == "cash" and p["orders_estimated"] is True


def test_rejected_exit_in_cutoff_mode():
    frames = {"A": bars([10.0] * 5, index=DATES[:5], volume=[1e6] * 4 + [0]), "B": bars([10.0] * 5, index=DATES[:5])}
    ev = make_eval([[NAN, NAN], [2, 1], [2, 1], [2, 1], [NAN, NAN]], frames=frames, timing=Timing.at("14:50"))
    p = build_payload(ev)
    a = _rows(p)[("A", "名A")]
    assert a["order_status"] == "rejected" and a["order_reasons"] == ["no_bar"]
    assert a["order_status_text"].startswith("未成交") and "无行情" in a["order_status_text"]
    assert "目标空仓 · 实际持有 A" in p["headline"]
    assert any("未成交订单: A 无行情" in n for n in p["notes"])


def test_fully_cash():
    ev = make_eval([[NAN, NAN], [NAN, NAN], [NAN, NAN]])
    p = build_payload(ev)
    assert p["headline"].endswith("目标空仓 · 净值 1.0000")
    cash = [r for r in p["matched"] if r["type"] == "cash"]
    assert [r["name"] for r in cash] == ["目标现金"]
    assert {r["action"] for r in p["matched"] if r["type"] != "cash"} == {"门控淘汰"}
    assert {r["gate_note"] for r in p["matched"] if r["type"] != "cash"} == {"主评分数据不足"}


def test_failed_buy_and_lot_residual_show_partial_and_actual_cash():
    ev = make_eval([[NAN, NAN], [2, NAN]], timing=Timing.at("14:50"), capital=1_550.0,
                   costs=CostModel(0.0, 0.0, 0.01, 100))
    p = build_payload(ev)
    a = _rows(p)[("A", "名A")]
    assert a["order_status"] == "partial" and a["action"] == "买入"
    assert a["order_status_text"].startswith("部分成交 100/")
    assert "资金不足" in a["order_status_text"] or "整手取整" in a["order_status_text"]
    assert any(r["name"] == "实际现金" for r in p["matched"] if r["type"] == "cash")


def test_late_run_is_in_headline_and_notes():
    ev = make_eval([[NAN, NAN], [2, 1]], timing=Timing.at("14:50"), late=True)
    p = build_payload(ev)
    assert p["headline"].endswith("已过收盘") and "已过收盘, 订单无法当日执行" in p["notes"]


def test_notes_state_conventions_and_price_basis():
    p = build_payload(make_eval([[NAN, NAN], [2, 1]]))
    assert p["notes"][0].startswith("模拟盘: 收盘信号, 次日收盘价成交")
    assert "前复权" in p["notes"][1] and "非实际账户" in p["notes"][1]


def test_rendered_email_uses_the_strategy_columns_and_cash_rows():
    ev = make_eval([[NAN, NAN], [2, 1], [2, 1], [2, 1], [NAN, NAN]])
    payload = {"job_name": JOB_NAME, "job_display_name": "黄金轮动", **build_payload(ev)}
    subject, plain, html = render_alert(payload, hit_fields_for(JOB_NAME))
    assert subject == f"黄金轮动 · {payload['headline']}" and "目标空仓 · 实际持有 A" in subject
    assert plain.splitlines()[0] == payload["headline"] and all(n in plain for n in payload["notes"])
    for label in ("操作", "下单", "订单状态", "目标权重", "实际权重", "主评分(门控前)", "门控"):
        assert label in html
    assert "目标现金" in html and "实际现金" in html and "100%" in plain
    assert "卖出" in html and "股" in html


def test_rendered_email_without_orders_keeps_columns_and_never_dangles():
    ev = make_eval([[NAN, NAN], [2, 1], [2, 1], [2, 1]])
    payload = {"job_name": JOB_NAME, "job_display_name": "黄金轮动", **build_payload(ev)}
    _, plain, html = render_alert(payload, hit_fields_for(JOB_NAME))
    for label in ("操作", "下单", "金额", "订单状态", "主评分(门控前)", "门控后得分", "排名"):
        assert label in html, label
    assert "-股" not in html and "-股" not in plain
    b = next(r for r in payload["matched"] if r["code"] == "B")
    assert b["order_desc"] is None and "order_status" in b, "keys stay (columns are always offered)"


def test_alert_percentages_are_compact_strings_but_runs_keep_numbers():
    ev = make_eval([[NAN, NAN], [2, 1], [2, 1], [2, 1]], capital=100_123.0)
    rows = {r["code"]: r for r in build_payload(ev)["matched"] if r["type"] != "cash"}
    actual = rows["A"]["actual_weight_pct"]
    assert isinstance(actual, str) and "." in actual and len(actual.split(".")[1]) <= 2, actual
    assert rows["A"]["target_weight_pct"] == 100
    stored = {r["code"]: r for r in build_run_result(ev)["codes"]}
    assert isinstance(stored["A"]["actual_weight_pct"], float) and stored["B"]["order_side"] is None


async def test_email_only_send_names_the_strategy(monkeypatch):
    from app.services.scheduler.channels import ChannelContext, bootstrap_channels, channel_registry
    from app.services.scheduler.channels import email as email_module

    bootstrap_channels()
    sent = {}

    class _Config:
        smtp_host = "smtp.local"
        recipients = ("ops@example.com",)

    async def fake_resolve(db, name):
        return _Config()

    async def fake_send(config, recipients, subject, body, html_body=None):
        sent.update(subject=subject, html=html_body, recipients=recipients)

    monkeypatch.setattr(email_module, "resolve_smtp_config", fake_resolve)
    monkeypatch.setattr(email_module, "send_email", fake_send)
    ev = make_eval([[NAN, NAN], [2, 1], [2, 1]])
    payload = {"job_name": JOB_NAME, "job_display_name": "黄金轮动", "strategy_id": 1, **build_payload(ev)}
    ctx = ChannelContext(db=None, settings=None, job_id=None, job_name=JOB_NAME, job_display_name="黄金轮动",
                         job_params={})
    await channel_registry.get("email").send(payload, ctx)
    assert "黄金轮动" in sent["subject"] and "门控后得分" in sent["html"]


def test_run_result_is_strict_json_and_carries_rows():
    ev = make_eval([[NAN, NAN], [np.inf, 1], [2, NAN]])
    result = build_run_result(ev)
    json.dumps(result, allow_nan=False)
    assert result["config"]["preset"] == "dual_slope20_26"
    assert {r["code"] for r in result["codes"]} == {"A", "B"}
    assert code_rows(ev)[0]["code"] in {"A", "B"}


def _blend_eval():
    from app.services.strategy.momentum import Blend, Component, Role
    from tests.strategy_helpers import daily_frames

    frames = daily_frames(n=120, seed=3)
    codes = list(frames)
    slope = {"weights": "quadratic", "annual": 250}
    signal = Blend((Component("primary", Role("log_slope", 20, slope, minimum=0.0, maximum=3.0)),
                    Component("secondary", Role("log_slope", 26, slope, minimum=0.0, maximum=10.0), kind="filter"),
                    Component("efficiency", Role("efficiency", 25), weight=0.375)))
    config = MomentumConfig("t", "t", signal, top_k=1, hold=MinHold(2, 0))
    result = replay(config, frames, codes, start_date=frames[codes[0]].index[40], capital=100_000.0,
                    costs=CostModel(0.0, 0.0, 0.0, 100))
    return Evaluation(spec=spec(), members=[UniverseMember("etf", c, f"名{c}") for c in codes], trigger="schedule",
                      started_at=at(15, 30), status="ok", as_of=result.last.date.date(), signal_basis="close",
                      late=False, today=None, result=result, committed=len(result.days))


def test_blend_runs_and_alerts_carry_every_role():
    ev = _blend_eval()
    result = build_run_result(ev)
    assert result["roles"] == ["primary", "secondary", "efficiency"]
    assert result["role_labels"] == {"primary": "主评分", "secondary": "过滤评分", "efficiency": "效率分量"}
    row = result["codes"][0]
    for role in result["roles"]:
        assert f"{role}_raw" in row and f"{role}_gate" in row
    payload = {"job_name": JOB_NAME, "job_display_name": "效率轮动", **build_payload(ev)}
    _, plain, html = render_alert(payload, hit_fields_for(JOB_NAME))
    assert "效率分量(门控前)" in html and "效率分量(门控前)" in plain


def test_two_role_runs_and_alerts_are_unchanged():
    ev = make_eval([[NAN, NAN], [2, 1], [2, 1], [2, 1]])
    result = build_run_result(ev)
    assert result["roles"] == ["primary"]
    assert {k for k in result["codes"][0] if k.endswith(("_raw", "_gate"))} == {
        "primary_raw", "secondary_raw", "primary_gate", "secondary_gate"}
    payload = {"job_name": JOB_NAME, "job_display_name": "黄金轮动", **build_payload(ev)}
    _, plain, html = render_alert(payload, hit_fields_for(JOB_NAME))
    assert "效率分量" not in html and "效率分量" not in plain


@pytest.mark.parametrize("job_name", ["ma_streak", "boll_band_touch"])
def test_scheduled_job_presentation_unchanged(job_name):
    from app.services.scheduler.jobs import bootstrap_jobs
    from app.services.scheduler.registry import job_registry

    bootstrap_jobs()
    assert hit_fields_for(job_name) == job_registry.get(job_name).hit_fields


# --------------------------------------------------------------------------- review B1 #5


def _assert_actual_order_state_agrees(ev):
    stored = build_run_result(ev)
    rows = {r["code"]: r for r in code_rows(ev)}
    assert stored["orders"], "the case must produce orders"
    for record in stored["orders"]:
        core = ev.result.order(record["order_id"])
        row = rows[record["code"]]
        assert record["status"] == core.status == row["order_status"]
        assert record["filled_shares"] == core.filled_shares == row["order_filled_shares"]
        assert record["reasons"] == core.reasons == row["order_reasons"]
    return stored, rows


def test_close_mode_pending_order_stores_its_actual_state_and_a_separate_estimate():
    ev = make_eval([[NAN, NAN], [2, 1], [2, 1], [2, 1], [NAN, NAN]])
    stored, rows = _assert_actual_order_state_agrees(ev)
    (record,) = stored["orders"]
    assert record["status"] == "pending" and record["filled_shares"] == 0 and record["price"] is None
    assert record["estimated"] is True and record["estimate"]["status"] == "filled"
    assert record["estimate"]["shares"] > 0 and record["estimate"]["side"] == "sell"
    row = rows["A"]
    assert row["order_amount"] is None and row["order_price"] is None
    assert row["estimate_status"] == "filled" and row["estimate_shares"] == row["order_shares"] > 0
    assert row["order_value"] == row["estimate_amount"] > 0


def test_close_mode_estimate_predicting_rejection():
    frames = {"A": bars([10.0] * 3, index=DATES[:3], volume=[1e6, 1e6, 0]), "B": bars([10.0] * 3, index=DATES[:3])}
    ev = make_eval([[NAN, NAN], [NAN, NAN], [2, 1]], frames=frames)
    stored, rows = _assert_actual_order_state_agrees(ev)
    (record,) = stored["orders"]
    assert record["status"] == "pending" and record["estimate"]["status"] == "rejected"
    assert record["estimate"]["reasons"] == ["no_bar"] and record["estimate"]["shares"] == 0
    assert rows["A"]["order_status"] == "pending" and rows["A"]["order_shares"] is None
    assert "预计无法成交" in rows["A"]["order_status_text"]


def test_close_mode_estimate_predicting_a_partial_fill():
    ev = make_eval([[NAN, NAN], [NAN, NAN], [2, NAN]], capital=1_550.0, costs=CostModel(0.0, 0.0, 0.01, 100))
    stored, rows = _assert_actual_order_state_agrees(ev)
    (record,) = stored["orders"]
    assert record["status"] == "pending" and record["filled_shares"] == 0
    assert record["estimate"]["status"] == "partial" and record["estimate"]["shares"] == 100
    assert rows["A"]["order_status_text"].startswith("待成交(预估) 100 股 · 预计部分成交")


def test_cutoff_mode_orders_are_actual_and_carry_no_estimate():
    ev = make_eval([[NAN, NAN], [2, NAN]], timing=Timing.at("14:50"), capital=1_550.0,
                   costs=CostModel(0.0, 0.0, 0.01, 100))
    stored, rows = _assert_actual_order_state_agrees(ev)
    (record,) = stored["orders"]
    assert record["status"] == "partial" and record["estimate"] is None and record["price"] is not None
    assert rows["A"]["estimate_status"] is None and rows["A"]["order_value"] == rows["A"]["order_amount"]


def test_stored_rows_carry_the_full_per_code_state():
    """Review C1 #3: a stored run is inspectable on its own (the replay of that day may differ)."""
    ev = make_eval([[NAN, NAN], [2, 1], [2, 1], [2, 1]])
    rows = {r["code"]: r for r in build_run_result(ev)["codes"]}
    for key in ("primary_raw", "primary_gate", "score", "rank", "target", "protected", "held",
                "target_weight_pct", "actual_weight_pct", "shares", "order_status", "order_price", "order_value"):
        assert key in rows["A"], key
    assert rows["A"]["target"] is True and rows["B"]["target"] is False


def test_alert_rows_show_fractional_shares_with_two_decimals():
    from app.services.strategy.presentation import _alert_row

    assert _alert_row({"shares": 1020.4081632653061})["shares"] == "1020.41"
    assert _alert_row({"shares": 1000})["shares"] == 1000
