"""CRUD for the in-app alert feed populated by the ``db`` notification channel."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.scheduled_job import Alert
from app.models.strategy import Strategy
from app.services.scheduler.jobs import bootstrap_jobs
from app.services.scheduler.registry import job_registry
from app.services.strategy.presentation import HIT_FIELDS as STRATEGY_HIT_FIELDS
from app.services.strategy.presentation import JOB_NAME as STRATEGY_JOB_NAME

# Display labels shown in AdminAlertView / email rendering for raw enum values stored in payloads.
# Matching these lets keyword search find what the operator sees on screen (e.g. "上轨", "死叉后阳线").
_ENUM_SEARCH_LABELS: tuple[tuple[str, str, str], ...] = (
    ("band", "upper", "上轨"),
    ("band", "lower", "下轨"),
    ("side", "below", "下方"),
    ("side", "above", "上方"),
    ("direction", "golden", "金叉"),
    ("direction", "dead", "死叉"),
    ("pattern", "dead_bullish", "死叉后阳线"),
    ("pattern", "golden_bearish", "金叉后阴线"),
    ("pattern", "any", "叉后反向K线"),
    ("trend", "up", "向上"),
    ("trend", "down", "向下"),
    ("trend", "short_up_long_down", "短上长下"),
    ("trend", "short_down_long_up", "短下长上"),
    ("prev_trend", "up", "向上"),
    ("prev_trend", "down", "向下"),
    ("prev_trend", "short_up_long_down", "短上长下"),
    ("prev_trend", "short_down_long_up", "短下长上"),
    ("trend_strength", "strong", "偏强"),
    ("trend_strength", "normal", "中性"),
    ("trend_strength", "weak", "偏弱"),
    ("trend_divergence", "bearish", "顶背离"),
    ("trend_divergence", "bullish", "底背离"),
    ("summary_source", "agent", "agent 讨论"),
    ("summary_source", "panel", "agent 讨论"),
    ("summary_source", "llm", "API 模型 LLM"),
    ("summary_source", "rules", "规则模板"),
    ("summary_source", "rules_fallback", "规则模板(回退)"),
)


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _job_label_pairs() -> list[tuple[str, str]]:
    bootstrap_jobs()
    pairs = [(spec.name, spec.label) for spec in job_registry.specs()]
    pairs.append((STRATEGY_JOB_NAME, "动量策略"))
    return pairs


def _keyword_clause(term: str, term_idx: int = 0):
    """Match a single search token against decoded JSON text values or rendered enum/job labels."""
    lowered = term.lower()
    pat_param = f"pat_{term_idx}"
    clauses = [
        text(
            f"EXISTS ("
            f"SELECT 1 FROM json_tree(alerts.payload) AS jt "
            f"WHERE jt.type = 'text' "
            f"AND COALESCE(CAST(jt.key AS TEXT), '') NOT IN ('market', 'type', 'frequency') "
            f"AND jt.atom LIKE :{pat_param} ESCAPE '\\'"
            f")"
        ).bindparams(**{pat_param: f"%{_escape_like(term)}%"})
    ]

    matched_pairs: list[tuple[str, str]] = [
        (key, raw) for key, raw, label in _ENUM_SEARCH_LABELS if lowered in label.lower()
    ]
    for job_key, job_label in _job_label_pairs():
        if lowered in job_label.lower():
            matched_pairs.append(("job_name", job_key))

    for idx, (field_key, raw_val) in enumerate(dict.fromkeys(matched_pairs)):
        k_param = f"ek_{term_idx}_{idx}"
        v_param = f"ev_{term_idx}_{idx}"
        clauses.append(
            text(
                f"EXISTS ("
                f"SELECT 1 FROM json_tree(alerts.payload) AS jt "
                f"WHERE jt.type = 'text' AND CAST(jt.key AS TEXT) = :{k_param} AND jt.atom = :{v_param}"
                f")"
            ).bindparams(**{k_param: field_key, v_param: raw_val})
        )
    return or_(*clauses)


def _frequency_clause(frequency: str):
    """Mirror frontend ``alertFrequency(payload)`` across universe-scan and single-target shapes."""
    return text(
        """
        CASE
          WHEN json_type(alerts.payload, '$.matched') = 'array' THEN (
            EXISTS (
              SELECT 1 FROM json_each(alerts.payload, '$.matched') AS m
              WHERE json_type(m.value, '$.frequency') = 'text'
                AND json_extract(m.value, '$.frequency') = :freq
            )
            AND NOT EXISTS (
              SELECT 1 FROM json_each(alerts.payload, '$.matched') AS m
              WHERE json_type(m.value, '$.frequency') = 'text'
                AND json_extract(m.value, '$.frequency') != ''
                AND json_extract(m.value, '$.frequency') != :freq
            )
          )
          ELSE (
            json_type(alerts.payload, '$.code') = 'text'
            AND json_type(alerts.payload, '$.frequency') = 'text'
            AND json_extract(alerts.payload, '$.frequency') = :freq
          )
        END
        """
    ).bindparams(freq=frequency)


def _apply_alert_filters(
    stmt,
    *,
    unread_only: bool = False,
    start: datetime | None = None,
    end: datetime | None = None,
    job_name: str | None = None,
    job_display_name: str | None = None,
    frequency: str | None = None,
    q: str | None = None,
):
    stmt = stmt.order_by(Alert.created_at.desc(), Alert.id.desc())
    if unread_only:
        stmt = stmt.where(Alert.read_at.is_(None))
    if start is not None:
        stmt = stmt.where(Alert.created_at >= start)
    if end is not None:
        stmt = stmt.where(Alert.created_at <= end)
    if job_name:
        stmt = stmt.where(func.json_extract(Alert.payload, "$.job_name") == job_name)
    if job_display_name:
        stmt = stmt.where(
            func.json_extract(Alert.payload, "$.job_display_name") == job_display_name
        )
    if frequency:
        stmt = stmt.where(_frequency_clause(frequency))
    if q and q.strip():
        terms = [t for t in q.strip().split() if t][:8]
        for idx, term in enumerate(terms):
            stmt = stmt.where(_keyword_clause(term, idx))
    return stmt


async def list_alerts(
    session: AsyncSession,
    *,
    unread_only: bool = False,
    start: datetime | None = None,
    end: datetime | None = None,
    job_name: str | None = None,
    job_display_name: str | None = None,
    frequency: str | None = None,
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[Alert]:
    """Return alerts newest-first, filtered by status, time range, task, frequency, and keyword.

    ``start`` / ``end`` are compared against ``created_at`` (naive UTC).
    """
    stmt = _apply_alert_filters(
        select(Alert),
        unread_only=unread_only,
        start=start,
        end=end,
        job_name=job_name,
        job_display_name=job_display_name,
        frequency=frequency,
        q=q,
    ).limit(limit).offset(offset)
    return list((await session.execute(stmt)).scalars().all())


async def list_alerts_raw(
    session: AsyncSession,
    *,
    unread_only: bool = False,
    start: datetime | None = None,
    end: datetime | None = None,
    job_name: str | None = None,
    job_display_name: str | None = None,
    frequency: str | None = None,
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[tuple[Any, ...]]:
    """Read matching alerts with raw JSON ``payload`` text so the event loop skips ORM JSON parsing."""
    stmt = _apply_alert_filters(
        select(
            Alert.id,
            Alert.job_id,
            text(
                "CASE WHEN json_type(alerts.payload, '$.job_name') = 'text' "
                "THEN json_extract(alerts.payload, '$.job_name') END"
            ),
            text(
                "CASE WHEN json_type(alerts.payload, '$.job_display_name') = 'text' "
                "THEN json_extract(alerts.payload, '$.job_display_name') END"
            ),
            Alert.created_at,
            Alert.read_at,
            text("CASE WHEN json_type(alerts.payload) = 'object' THEN alerts.payload ELSE '{}' END"),
        ).select_from(Alert),
        unread_only=unread_only,
        start=start,
        end=end,
        job_name=job_name,
        job_display_name=job_display_name,
        frequency=frequency,
        q=q,
    ).limit(limit).offset(offset)
    return [tuple(r) for r in (await session.execute(stmt)).all()]


def _iso_json(value: datetime | str | None) -> str:
    if value is None:
        return "null"
    if isinstance(value, datetime):
        return json.dumps(value.isoformat())
    return json.dumps(str(value).replace(" ", "T", 1))


def alerts_json(rows: list[tuple[Any, ...]]) -> str:
    """Serialize ``list_alerts_raw`` rows into a JSON array without decoding nested payloads."""
    if not rows:
        return "[]"
    dumps = json.dumps
    items = [
        f'{{"id":{int(row_id)},'
        f'"job_id":{"null" if job_id is None else int(job_id)},'
        f'"job_name":{dumps(job_name)},'
        f'"job_display_name":{dumps(job_display_name)},'
        f'"created_at":{_iso_json(created_at)},'
        f'"read_at":{_iso_json(read_at)},'
        f'"payload":{payload_json}}}'
        for row_id, job_id, job_name, job_display_name, created_at, read_at, payload_json in rows
    ]
    return f"[{','.join(items)}]"


async def list_filter_options(session: AsyncSession) -> dict[str, Any]:
    """Return alert presentation metadata, distinct stored tasks/frequencies, and existing strategy IDs."""
    rows = (
        await session.execute(
            text(
                """
                SELECT DISTINCT
                  CASE WHEN json_type(alerts.payload, '$.job_name') = 'text'
                    THEN json_extract(alerts.payload, '$.job_name') END AS job_name,
                  CASE WHEN json_type(alerts.payload, '$.job_display_name') = 'text'
                    THEN json_extract(alerts.payload, '$.job_display_name') END AS job_display_name,
                  CASE
                    WHEN json_type(alerts.payload, '$.matched') = 'array'
                      AND json_type(alerts.payload, '$.matched[0].frequency') = 'text'
                    THEN NULLIF(json_extract(alerts.payload, '$.matched[0].frequency'), '')
                    WHEN json_type(alerts.payload, '$.code') = 'text'
                      AND json_type(alerts.payload, '$.frequency') = 'text'
                    THEN NULLIF(json_extract(alerts.payload, '$.frequency'), '')
                  END AS freq
                FROM alerts
                """
            )
        )
    ).all()

    job_names = sorted({r[0] for r in rows if r[0]})
    seen_tasks: set[tuple[str | None, str]] = set()
    tasks: list[dict[str, str | None]] = []
    for jn, jdn, _freq in rows:
        if jdn and jdn.strip():
            key = (jn or None, jdn)
            if key not in seen_tasks:
                seen_tasks.add(key)
                tasks.append({"job_name": key[0], "job_display_name": jdn})
    tasks.sort(key=lambda item: (item["job_display_name"] or "", item["job_name"] or ""))

    frequencies = sorted({r[2] for r in rows if r[2]})

    strategy_ids = list(
        (await session.execute(select(Strategy.id).order_by(Strategy.id))).scalars().all()
    )

    bootstrap_jobs()
    job_types: list[dict[str, Any]] = [
        {
            "name": spec.name,
            "label": spec.label,
            "alerting": len(spec.hit_fields) > 0,
            "hit_fields": [
                {"name": f.key, "label": f.label, "template": f.template}
                for f in spec.hit_fields
            ],
        }
        for spec in job_registry.specs()
    ]
    job_types.append(
        {
            "name": STRATEGY_JOB_NAME,
            "label": "动量策略",
            "alerting": True,
            "hit_fields": [
                {"name": f.key, "label": f.label, "template": f.template}
                for f in STRATEGY_HIT_FIELDS
            ],
        }
    )

    return {
        "job_names": job_names,
        "tasks": tasks,
        "frequencies": frequencies,
        "job_types": job_types,
        "strategy_ids": strategy_ids,
    }


async def count_unread(session: AsyncSession) -> int:
    stmt = select(func.count()).select_from(Alert).where(Alert.read_at.is_(None))
    return int((await session.execute(stmt)).scalar_one())


async def alerts_fingerprint(session: AsyncSession) -> tuple[int, int, int]:
    """Return ``(max_id, total_count, unread_count)`` using index/PK metadata only.

    Because ``alerts.id`` is ``AUTOINCREMENT``, ``payload`` is immutable, and ``read_at`` transitions
    only from ``NULL`` to non-``NULL``, this 3-tuple changes on every insert, mark-read, or delete.
    """
    max_id, total = (
        await session.execute(
            select(func.coalesce(func.max(Alert.id), 0), func.count()).select_from(Alert)
        )
    ).one()
    unread = await count_unread(session)
    return int(max_id), int(total), unread


async def get_alert(session: AsyncSession, alert_id: int) -> Alert | None:
    return (
        await session.execute(select(Alert).where(Alert.id == alert_id))
    ).scalar_one_or_none()


async def mark_read(session: AsyncSession, alert: Alert) -> Alert:
    if alert.read_at is None:
        alert.read_at = func.now()
    await session.commit()
    await session.refresh(alert)
    return alert


async def mark_all_read(session: AsyncSession) -> int:
    """Mark every unread alert read; return how many were affected."""
    result = await session.execute(
        update(Alert).where(Alert.read_at.is_(None)).values(read_at=func.now())
    )
    await session.commit()
    return int(result.rowcount or 0)


async def delete_alert(session: AsyncSession, alert: Alert) -> None:
    await session.delete(alert)
    await session.commit()


async def delete_alerts(session: AsyncSession, alert_ids: list[int]) -> int:
    """Delete the given alerts by id (ignoring missing ids); return rows removed."""
    ids = list(dict.fromkeys(alert_ids))
    if not ids:
        return 0
    deleted = 0
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        result = await session.execute(delete(Alert).where(Alert.id.in_(chunk)))
        deleted += int(result.rowcount or 0)
    await session.commit()
    return deleted


async def clear_read(session: AsyncSession) -> int:
    """Delete all alerts already marked read; return how many were removed."""
    result = await session.execute(delete(Alert).where(Alert.read_at.is_not(None)))
    await session.commit()
    return int(result.rowcount or 0)
