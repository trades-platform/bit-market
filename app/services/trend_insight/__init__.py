"""Single-instrument trend scoring + summary, shared by the chat tool, scheduled jobs and REST.

Pure core (``series`` → ``frame`` → ``labels`` → ``brief``) on top of the momentum scorers; data
arrives through the :class:`BarsSource` port and narration through a :class:`Summarizer`.
"""

from __future__ import annotations

from app.services.trend_insight.app import FETCH_MARGIN, TrendReport, analyze_trend, analyze_trends
from app.services.trend_insight.brief import DETAILS, TrendBrief, extract_numbers, make_brief
from app.services.trend_insight.frame import TrendFrame, compute, rolling_percentile
from app.services.trend_insight.labels import Labels, label
from app.services.trend_insight.ports import (
    BarsSource,
    FetchResult,
    Subject,
    clean_label,
    display_label,
    one_line,
    result_from_kline,
)
from app.services.trend_insight.profile import (
    PROFILES,
    Indicator,
    TrendProfile,
    profile_names,
    resolve_profile,
)
from app.services.trend_insight.series import bars_from_kline
from app.services.trend_insight.summarize import (
    LlmOutputError,
    LlmSummarizer,
    RulesSummarizer,
    Summarizer,
    Summary,
    validate_llm_output,
)

__all__ = [
    "DETAILS",
    "FETCH_MARGIN",
    "PROFILES",
    "BarsSource",
    "FetchResult",
    "Indicator",
    "Labels",
    "LlmOutputError",
    "LlmSummarizer",
    "RulesSummarizer",
    "Subject",
    "Summarizer",
    "Summary",
    "TrendBrief",
    "TrendFrame",
    "TrendProfile",
    "TrendReport",
    "analyze_trend",
    "analyze_trends",
    "bars_from_kline",
    "clean_label",
    "compute",
    "display_label",
    "extract_numbers",
    "label",
    "make_brief",
    "one_line",
    "profile_names",
    "resolve_profile",
    "result_from_kline",
    "rolling_percentile",
    "validate_llm_output",
]
