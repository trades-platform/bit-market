from fastapi import APIRouter

from app.api.ai_settings import router as ai_settings_router
from app.api.alert import router as alert_router
from app.api.analysis import router as analysis_router
from app.api.auth import router as auth_router
from app.api.conversations import router as conversations_router
from app.api.email_config import router as email_config_router
from app.api.futures import router as futures_router
from app.api.group import router as group_router
from app.api.health import router as health_router
from app.api.hk_connect import router as hk_connect_router
from app.api.holding import router as holding_router
from app.api.indicators import router as indicators_router
from app.api.instrument import router as instrument_router
from app.api.llm_provider import router as llm_provider_router
from app.api.ma_proximity_state import router as ma_proximity_router
from app.api.market import router as market_router
from app.api.pat import router as pat_router
from app.api.preferences import router as preferences_router
from app.api.relative_strength import router as relative_strength_router
from app.api.scheduled_job import router as scheduled_job_router
from app.api.screening import router as screening_router
from app.api.sector_sync import router as sector_sync_router
from app.api.strategy import router as strategy_router
from app.api.strategy_pool import router as strategy_pool_router
from app.api.trend_agent_presets import router as trend_agent_presets_router
from app.api.trend_insight import router as trend_insight_router
from app.api.trend_state import router as trend_state_router

api_router = APIRouter()
api_router.include_router(health_router)
api_router.include_router(auth_router)
api_router.include_router(market_router)
api_router.include_router(instrument_router)
api_router.include_router(group_router)
api_router.include_router(holding_router)
api_router.include_router(screening_router)
api_router.include_router(trend_state_router)
# Before trend_insight: its `/trend-insight/{code}` would otherwise take `/trend-insight/agents`.
api_router.include_router(trend_agent_presets_router)
api_router.include_router(trend_insight_router)
api_router.include_router(ma_proximity_router)
api_router.include_router(analysis_router)
api_router.include_router(conversations_router)
api_router.include_router(llm_provider_router)
api_router.include_router(ai_settings_router)
api_router.include_router(email_config_router)
api_router.include_router(alert_router)
api_router.include_router(scheduled_job_router)
api_router.include_router(futures_router)
api_router.include_router(hk_connect_router)
api_router.include_router(sector_sync_router)
api_router.include_router(pat_router)
api_router.include_router(preferences_router)
api_router.include_router(relative_strength_router)
api_router.include_router(strategy_router)
api_router.include_router(strategy_pool_router)
api_router.include_router(indicators_router)
