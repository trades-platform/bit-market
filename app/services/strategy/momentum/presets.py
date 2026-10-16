"""The four ported presets.

Sources (read-only): ``quant-strategies/backtest/strategies/etf_momentum/dual_slope20_26.toml``
(``dual_slope20_26``, ``dual_slope20_26_p2018``) and ``dual_slope_rsrs.toml``
(``dual_slope_rsrs_top2``, ``dual_slope_rsrs_defend``), all on the ``cross_asset`` base
(cash when nothing qualifies). Each preset carries its TOML ``codes`` as its default pool, in TOML
order (the tie-break order), used when a strategy's ``pool_kind`` is ``preset`` (design D19); a group
or list overrides it. Exchange suffixes are dropped: bit-market identities are ``(type, code)``.
Labels and help may describe the default pool but never historical periods.
"""

from __future__ import annotations

from app.services.strategy.momentum.errors import ConfigurationError
from app.services.strategy.momentum.hold import MinHold
from app.services.strategy.momentum.replay import MomentumConfig, PoolEntry
from app.services.strategy.momentum.signal import DualMomentum, Role

_SLOPE = {"weights": "quadratic", "annual": 250}

#: Labels from the source TOML comments.
_LABELS = {
    "518880": "黄金", "513100": "纳指", "159915": "创业板", "513030": "德国", "162719": "石油LOF",
    "159985": "豆粕", "513520": "日经", "511010": "国债",
}


def _pool(*codes: str) -> tuple[PoolEntry, ...]:
    return tuple(PoolEntry("etf", code, _LABELS[code]) for code in codes)


# The TOML ``codes`` lists, in TOML order.
_POOL7 = _pool("518880", "513100", "159915", "513030", "162719", "159985", "513520")
_POOL5 = _pool("518880", "513100", "159915", "513030", "162719")
_POOL_DEFEND = _pool("518880", "159985", "513100", "159915", "511010")


def _slope20_26() -> DualMomentum:
    return DualMomentum(
        primary=Role("log_slope", 20, _SLOPE, minimum=0.0, maximum=3.0),
        secondary=Role("log_slope", 26, _SLOPE, minimum=0.0, maximum=10.0),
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
    ),
    "dual_slope_rsrs_top2": MomentumConfig(
        key="dual_slope_rsrs_top2",
        label="22 斜率 + RSRS · 前2等权",
        signal=DualMomentum(
            primary=Role("log_slope", 22, _SLOPE, minimum=0.0, maximum=5.0),
            secondary=Role("rsrs_momentum", 20, minimum=0.1),
        ),
        top_k=2,
        hold=MinHold(2, 0),
        help="主评分 22 日加权对数斜率须在 (0, 5), RSRS(20) z 值须 > 0.1; 前 2 各 50%, 只 1 只达标时另一半持币。"
        "默认池 7 只: 黄金、纳指、创业板、德国、石油LOF、豆粕、日经。",
        pool=_POOL7,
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
        help="主评分 25 日加权对数斜率须在 (0, 5), RSRS(25) z 值须 > 0.1; 前 1 全仓。"
        "默认池 5 只(含国债): 黄金、豆粕、纳指、创业板、国债; 改用分组或列表时国债不会自动加入。",
        pool=_POOL_DEFEND,
    ),
}


def get_preset(key: str) -> MomentumConfig:
    if key not in PRESETS:
        raise ConfigurationError(f"unknown preset {key!r}; available: {', '.join(PRESETS)}")
    return PRESETS[key]
