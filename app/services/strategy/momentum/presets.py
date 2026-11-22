"""The ported presets.

Sources (read-only): ``quant-strategies/backtest/strategies/etf_momentum/dual_slope20_26.toml``
(``dual_slope20_26``, ``dual_slope20_26_p2018``), ``dual_slope_rsrs.toml``
(``dual_slope_rsrs_top2``, ``dual_slope_rsrs_defend``, ``dual_slope_rsrs_defend_hyst``) and
``dual_slope_eff.toml`` (all eight of
its variants, see below), all on the ``cross_asset`` base (cash when nothing qualifies). Each
preset carries its TOML ``codes`` as its default pool, in TOML order (the tie-break order), used when
a strategy's ``pool_kind`` is ``preset`` (design D19); a strategy pool overrides it. Exchange
suffixes are dropped: bit-market identities are ``(type, code)``. Labels and help may describe the
default pool but never historical periods.

A preset carries scoring and position rules, plus a default pool; the pool can be changed at run
time (a group or list), so a source variant that differs from another only by its pool is not a
preset of its own: the source's former ``dual_slope_eff375_pool9_rsrs_buffer`` and
``..._pool9_rsrs_buffer_loose`` (since unregistered there and folded into the 7-code variants) are
``dual_slope_eff375_rsrs_buffer`` / ``..._loose`` run on the 9-code pool (their other difference,
``t_plus_zero``, is not ported). A variant whose scoring differs keeps a key of its own without the
pool suffix: the source ``dual_slope_eff625_pool9`` is ``dual_slope_eff625``, defaulting to its TOML
9-code pool. Where the source restricts a rule to one pool (its validation only covered that pool)
the help says so; it is not enforced.

Not ported: the TOML ``t_plus_zero`` lists and the source ``benchmark``.

``t_plus_zero`` only sets the source broker's same-day sell lock (``SymbolRule.t_plus``): it never
reaches a score, a gate, a selection or a weight, and the paper broker fills a day after the buy
that opened a position, so the lock cannot bind here.

``benchmark`` (510300) is not report-only in the source: its runner adds the benchmark to the
engine universe, and the engine's clock is the union of the universe's dates. A trading day only
the benchmark has is a bar there — it shifts every scoring window, the hold ages (``min_hold`` counts
bars) and when a rebalance happens. bit-market's timeline is the union of the pool members' dates
and takes no separate clock data, so parity with the source is promised only where the benchmark
trades on no day the pool does not (a calendar shared with the pool members, as for an all-A-share
ETF pool on full data).
"""

from __future__ import annotations

from app.services.strategy.momentum.errors import ConfigurationError
from app.services.strategy.momentum.hold import MinHold
from app.services.strategy.momentum.policy import RsrsCashBuffer
from app.services.strategy.momentum.replay import MomentumConfig, PoolEntry
from app.services.strategy.momentum.selection import RatioHysteresis, WaveletBreadth
from app.services.strategy.momentum.signal import Blend, Component, DualMomentum, Role

#: The preset families, one per source TOML, in display order (served as ``preset_families``).
PRESET_FAMILY_LABELS: dict[str, str] = {
    "dual_slope": "斜率双门控",
    "dual_slope_rsrs": "斜率 + RSRS",
    "dual_slope_eff": "斜率效率轮动",
}

_SLOPE = {"weights": "quadratic", "annual": 250}

#: Labels from the source TOML comments.
_LABELS = {
    "518880": "黄金", "513100": "纳指", "159915": "创业板", "513030": "德国", "162719": "石油LOF",
    "159985": "豆粕", "513520": "日经", "511010": "国债", "159518": "标普油气", "588000": "科创50",
    "513090": "香港证券",
}


def _pool(*codes: str) -> tuple[PoolEntry, ...]:
    return tuple(PoolEntry("etf", code, _LABELS[code]) for code in codes)


# The TOML ``codes`` lists, in TOML order.
_POOL7 = _pool("518880", "513100", "159915", "513030", "162719", "159985", "513520")
_POOL5 = _pool("518880", "513100", "159915", "513030", "162719")
_POOL_DEFEND = _pool("518880", "159985", "513100", "159915", "511010")
_POOL9 = _pool("518880", "513100", "159915", "513030", "159518", "159985", "513520", "588000", "513090")

_POOL7_HELP = "黄金、纳指、创业板、德国、石油LOF、豆粕、日经"
_POOL9_HELP = "黄金、纳指、创业板、德国、标普油气、豆粕、日经、科创50、香港证券"


def _slope20_26() -> DualMomentum:
    return DualMomentum(
        primary=Role("log_slope", 20, _SLOPE, minimum=0.0, maximum=3.0),
        secondary=Role("log_slope", 26, _SLOPE, minimum=0.0, maximum=10.0),
    )


def _slope_eff(efficiency_weight: float = 0.375, min_survivors: int = 1) -> Blend:
    """The dual_slope20_26 gates, ranked by z(log_slope n20) x 1 + z(efficiency n25) x weight."""
    return Blend(
        components=(
            Component("primary", Role("log_slope", 20, _SLOPE, minimum=0.0, maximum=3.0)),
            Component("secondary", Role("log_slope", 26, _SLOPE, minimum=0.0, maximum=10.0), kind="filter"),
            Component("efficiency", Role("efficiency", 25), weight=efficiency_weight),
        ),
        mode="zsum",
        min_survivors=min_survivors,
    )


_EFF_HELP = (
    "主评分 20 日加权对数斜率须在 (0, 3), 过滤评分 26 日须在 (0, 10); 合格者内按 "
    "z(20 日斜率)×1 + z(25 日路径效率)×{w} 排名 (z 为当日合格者的横截面 z 分数); 前 1; 最短持有 2 根。"
)
_RSRS_HELP = "第一名自身 RSRS(20) 动量低于 {thr} 时仓位减至 60%, 其余 40% 持币; 持仓中 RSRS 状态翻转即按新仓位调仓。"
_POOL9_VARIANT_HELP = (
    "源原有的 9 只池版本 ({key}) 已取消注册并入本版, 规则相同, 运行时选 9 只池 ({pool}) 即可复现; "
    "其 t_plus_zero/benchmark 不移植。"
)


def _eff_preset(key: str, label: str, help: str, pool, *, weight: float = 0.375, min_survivors: int = 1,
                policy=None, selection=None) -> MomentumConfig:
    extra = {} if policy is None else {"policy": policy}
    if selection is not None:
        extra["selection"] = selection
    return MomentumConfig(
        key=key, label=label, signal=_slope_eff(weight, min_survivors), top_k=1, hold=MinHold(2, 0),
        help=help, pool=pool, family="dual_slope_eff", **extra,
    )


_EFF_PRESETS = (
    _eff_preset(
        "dual_slope_eff375", "斜率效率轮动 · 20/26 门控",
        _EFF_HELP.format(w="0.375") + "全仓。默认池 7 只: " + _POOL7_HELP + "。", _POOL7,
    ),
    _eff_preset(
        "dual_slope_eff375_rsrs_buffer", "斜率效率轮动 · RSRS破0减至6成仓",
        _EFF_HELP.format(w="0.375") + _RSRS_HELP.format(thr="0") + "默认池 7 只: " + _POOL7_HELP + "。"
        + _POOL9_VARIANT_HELP.format(key="dual_slope_eff375_pool9_rsrs_buffer", pool=_POOL9_HELP),
        _POOL7, policy=RsrsCashBuffer(rsrs_window=20, rsrs_threshold=0.0, weak_weight=0.60),
    ),
    _eff_preset(
        "dual_slope_eff375_rsrs_buffer_loose", "斜率效率轮动 · RSRS破-0.2减至6成仓",
        _EFF_HELP.format(w="0.375") + _RSRS_HELP.format(thr="-0.2") + "默认池 7 只: " + _POOL7_HELP + "。"
        + _POOL9_VARIANT_HELP.format(key="dual_slope_eff375_pool9_rsrs_buffer_loose", pool=_POOL9_HELP),
        _POOL7, policy=RsrsCashBuffer(rsrs_window=20, rsrs_threshold=-0.20, weak_weight=0.60),
    ),
    _eff_preset(
        "dual_slope_eff375_rsrs_buffer_z120", "斜率效率轮动 · RSRS长参照(M=120)破0减至6成仓",
        _EFF_HELP.format(w="0.375") + "第一名自身 RSRS(20) 动量低于 0 时仓位减至 60%, 其余 40% 持币; "
        "持仓中 RSRS 状态翻转即按新仓位调仓。与 RSRS破0减至6成仓相同, 仅 RSRS 标准分的参照窗口由默认 "
        "2×20=40 拉长到 M=120 (长参照), 需 20+120=140 根日线历史。默认池 7 只: " + _POOL7_HELP + "。",
        _POOL7, policy=RsrsCashBuffer(rsrs_window=20, z_window=120, rsrs_threshold=0.0, weak_weight=0.60),
    ),
    _eff_preset(
        "dual_slope_eff625", "斜率效率轮动 · 效率权重0.625",
        _EFF_HELP.format(w="0.625") + "全仓。默认池 9 只: " + _POOL9_HELP + "。"
        "适用池: 仅 9 只池 (7 只池上效率权重 0.625 不稳, 源策略不用于 7 只池)。源 key: dual_slope_eff625_pool9。",
        _POOL9, weight=0.625,
    ),
    _eff_preset(
        "dual_slope_eff375_ms2", "斜率效率轮动 · 广度门(合格<2只持币)",
        _EFF_HELP.format(w="0.375") + "全仓; 当天通过全部门控的成员少于 2 只时整池持币。默认池 7 只: "
        + _POOL7_HELP + "。适用池: 仅 7 只池 (9 只池上变差, 源策略不用于 9 只池)。",
        _POOL7, min_survivors=2,
    ),
    _eff_preset(
        "dual_slope_eff375_wb", "斜率效率轮动 · 去噪斜率+双窗广度门",
        _EFF_HELP.format(w="0.375") + "全仓。W: 排名分中的 z(20 日斜率) 改用 db2 小波去噪后近 32 日收盘路径的斜率"
        "(只改变合格者之间的座次, 零成交日视为缺失); B: 池内近 30 日收益为正不足半数且近 5 日为正达半数"
        "(熊市反弹)时不开新仓, 在位与最短持有保护成员照常, 失门离场不受影响。默认池 7 只: " + _POOL7_HELP
        + "。适用池: 仅 7 只池 (源策略只在 7 只池登记)。",
        _POOL7, selection=WaveletBreadth(wavelet=True, wavelet_mode="component", basis="db2", breadth=True),
    ),
    _eff_preset(
        "dual_slope_eff375_b", "斜率效率轮动 · 双窗广度门",
        _EFF_HELP.format(w="0.375") + "全仓; 不做小波去噪。B: 池内近 30 日收益为正不足半数且近 5 日为正达半数"
        "(熊市反弹)时不开新仓, 在位与最短持有保护成员照常, 失门离场不受影响; 30 日、5 日双低放行。默认池 7 只: "
        + _POOL7_HELP + "。适用池: 仅 7 只池 (源策略只在 7 只池登记)。",
        _POOL7, selection=WaveletBreadth(breadth=True),
    ),
)


PRESETS: dict[str, MomentumConfig] = {
    "dual_slope20_26": MomentumConfig(
        key="dual_slope20_26",
        label="20/26 斜率双门控",
        signal=_slope20_26(),
        top_k=1,
        hold=MinHold(2, 0),
        help="主评分 20 日加权对数斜率须在 (0, 3), 过滤评分 26 日须在 (0, 10); 前 1 全仓; 最短持有 2 根。"
        "默认池 7 只: 黄金、纳指、创业板、德国、石油LOF、豆粕、日经。",
        pool=_POOL7,
        family="dual_slope",
    ),
    "dual_slope20_26_p2018": MomentumConfig(
        key="dual_slope20_26_p2018",
        label="20/26 斜率双门控 (p2018, 5 只精简池)",
        signal=_slope20_26(),
        top_k=1,
        hold=MinHold(2, 0),
        help="参数与 dual_slope20_26 完全相同, 默认池为 5 只精简池: 黄金、纳指、创业板、德国、石油LOF; "
        "不限定起始日期——回放从策略的起始日开始。",
        pool=_POOL5,
        family="dual_slope",
    ),
    "dual_slope_rsrs_top2": MomentumConfig(
        key="dual_slope_rsrs_top2",
        label="22 斜率 + RSRS · 前2等权",
        signal=DualMomentum(
            primary=Role("log_slope", 22, _SLOPE, minimum=0.0, maximum=5.0),
            secondary=Role("rsrs_momentum", 20, minimum=0.1),
        ),
        top_k=2,
        hold=MinHold(1, 0),
        help="主评分 22 日加权对数斜率须在 (0, 5), RSRS(20) z 值须 > 0.1; 前 2 各 50%, 只 1 只达标时另一半持币; "
        "最短持有 1 根 (即无最短持有保护)。默认池 7 只: 黄金、纳指、创业板、德国、石油LOF、豆粕、日经。",
        pool=_POOL7,
        family="dual_slope_rsrs",
    ),
    "dual_slope_rsrs_defend": MomentumConfig(
        key="dual_slope_rsrs_defend",
        label="25 斜率 + RSRS · 防守",
        signal=DualMomentum(
            primary=Role("log_slope", 25, _SLOPE, minimum=0.0, maximum=5.0),
            secondary=Role("rsrs_momentum", 25, minimum=0.1),
        ),
        top_k=1,
        hold=MinHold(2, 0),
        help="主评分 25 日加权对数斜率须在 (0, 5), RSRS(25) z 值须 > 0.1; 前 1 全仓; 最短持有 2 根。"
        "默认池 5 只(含国债): 黄金、豆粕、纳指、创业板、国债; 改用自定义标的池时国债不会自动加入。",
        pool=_POOL_DEFEND,
        family="dual_slope_rsrs",
    ),
    "dual_slope_rsrs_defend_hyst": MomentumConfig(
        key="dual_slope_rsrs_defend_hyst",
        label="25 斜率 + RSRS · 防守 · 相对滞后换仓",
        signal=DualMomentum(
            primary=Role("log_slope", 25, _SLOPE, minimum=0.0, maximum=5.0),
            secondary=Role("rsrs_momentum", 25, minimum=0.1),
        ),
        top_k=1,
        hold=MinHold(2, 0),
        selection=RatioHysteresis(margin_ratio=0.15),
        help="与 25 斜率 + RSRS · 防守相同, 另加相对滞后换仓: 在位者分数落后第一名不超过 15% (相对 |最高分|) "
        "就不换仓。默认池 5 只(含国债): 黄金、豆粕、纳指、创业板、国债。",
        pool=_POOL_DEFEND,
        family="dual_slope_rsrs",
    ),
    **{p.key: p for p in _EFF_PRESETS},
}


def get_preset(key: str) -> MomentumConfig:
    if key not in PRESETS:
        raise ConfigurationError(f"unknown preset {key!r}; available: {', '.join(PRESETS)}")
    return PRESETS[key]
