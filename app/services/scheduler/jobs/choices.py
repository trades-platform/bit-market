"""Shared operator-facing choices for scheduled-job params.

Instrument type is offered by four jobs, so its labels live here rather than
being written out four times. They were previously only in the admin form, which
meant the stored value was translated in one place and rendered raw everywhere
else -- including in any text composed from it.
"""

from __future__ import annotations

from app.models.instrument import InstrumentType
from app.services.scheduler.registry import ParamOption

_INSTRUMENT_TYPE_LABELS = {
    InstrumentType.ETF: "ETF",
    InstrumentType.CN_STOCK: "A 股",
    InstrumentType.HK_STOCK: "港股",
    InstrumentType.US_STOCK: "美股",
    InstrumentType.FUTURES: "期货",
    InstrumentType.SECTOR: "板块",
}

#: Every instrument type, as an operator picks it.
SCOPE_TYPE_OPTIONS: tuple[ParamOption, ...] = tuple(
    # Keyed off the enum itself, so a new instrument type fails here rather than
    # silently appearing in the form as its raw value.
    ParamOption(value=t.value, label=_INSTRUMENT_TYPE_LABELS[t])
    for t in InstrumentType
)
